"""Shared SQLite storage for durable application state."""

from __future__ import annotations

import json
import hashlib
import re
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from src.infra.runtime_logging import application_data_directory


STATE_DIRECTORY_NAME = "State"
DATABASE_FILE_NAME = "capswriter.db"
SCHEMA_VERSION = 11
_schema_lock = threading.Lock()
_initialized_tables: dict[Path, frozenset[str]] = {}


def database_path() -> Path:
    return application_data_directory() / STATE_DIRECTORY_NAME / DATABASE_FILE_NAME


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(path, timeout=3.0)
    database.row_factory = sqlite3.Row
    try:
        database.execute("PRAGMA busy_timeout=3000")
        database.execute("PRAGMA foreign_keys=ON")
        _initialize(database, path)
        yield database
    finally:
        database.close()


def _table_names(database: sqlite3.Connection) -> frozenset[str]:
    return frozenset(
        row[0]
        for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")
    )


def _schema_state(database: sqlite3.Connection) -> tuple[int, frozenset[str]]:
    # A different build may have upgraded or replaced the file since the last
    # connection. A cached path alone is never sufficient to authorize writes.
    tables = _table_names(database)
    if "schema_meta" not in tables:
        return 0, tables
    row = database.execute(
        "SELECT value FROM schema_meta WHERE key='schema_version'"
    ).fetchone()
    if row is None:
        return 0, tables
    try:
        version = int(row[0])
    except (ValueError, TypeError) as exc:
        raise sqlite3.DatabaseError("Invalid CapsWriter schema version") from exc
    if not 0 <= version <= SCHEMA_VERSION:
        raise sqlite3.DatabaseError(
            f"Unsupported CapsWriter schema version {version} (maximum {SCHEMA_VERSION})"
        )
    return version, tables


def _execute_ddl(database: sqlite3.Connection, script: str) -> None:
    # sqlite3.executescript() commits a pending transaction before running.
    # Keep schema creation, data conversion and the version marker atomic.
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            database.execute(statement)
            statement = ""
    if statement.strip():
        raise sqlite3.ProgrammingError("Incomplete schema statement")


def _initialize(database: sqlite3.Connection, path: Path) -> None:
    resolved = path.resolve()
    version, tables = _schema_state(database)
    if version == SCHEMA_VERSION and _initialized_tables.get(resolved) == tables:
        return
    with _schema_lock:
        database.execute("PRAGMA journal_mode=WAL")
        database.execute("BEGIN IMMEDIATE")
        previous_schema_version, tables = _schema_state(database)
        if (
            previous_schema_version == SCHEMA_VERSION
            and _initialized_tables.get(resolved) == tables
        ):
            database.rollback()
            return
        _execute_ddl(
            database,
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS finalized_history (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                asr_text TEXT NOT NULL DEFAULT '',
                polish_textbox_context TEXT,
                polish_history_context_json TEXT,
                original_text TEXT NOT NULL,
                current_text TEXT NOT NULL,
                tracking_status TEXT NOT NULL,
                committed_at REAL NOT NULL,
                modified_at REAL
            );
            CREATE INDEX IF NOT EXISTS finalized_history_session
                ON finalized_history(session_id);
            CREATE TABLE IF NOT EXISTS daily_input_stats (
                day TEXT PRIMARY KEY,
                character_count INTEGER NOT NULL,
                last_logged_count INTEGER NOT NULL,
                audio_duration_seconds REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS correction_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL UNIQUE,
                asr_text TEXT NOT NULL DEFAULT '',
                polish_textbox_context TEXT,
                polish_history_context_json TEXT,
                committed_text TEXT NOT NULL,
                corrected_text TEXT NOT NULL,
                event_revision INTEGER NOT NULL DEFAULT 1,
                processed_revision INTEGER NOT NULL DEFAULT 0,
                first_observed_at REAL NOT NULL,
                last_observed_at REAL NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL DEFAULT 0,
                lease_until REAL NOT NULL DEFAULT 0,
                last_error TEXT
            );
            CREATE INDEX IF NOT EXISTS correction_events_due
                ON correction_events(
                    processed_revision,
                    next_attempt_at,
                    lease_until,
                    last_observed_at
                );
            CREATE TABLE IF NOT EXISTS learned_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_key TEXT NOT NULL UNIQUE,
                preferred_value TEXT NOT NULL,
                avoid_values_json TEXT NOT NULL DEFAULT '[]',
                confidence REAL NOT NULL,
                status TEXT NOT NULL,
                manual_override INTEGER NOT NULL DEFAULT 0,
                user_reviewed INTEGER NOT NULL DEFAULT 0,
                evidence_count INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_matched_at REAL,
                match_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS learned_rules_status
                ON learned_rules(status);
            CREATE TABLE IF NOT EXISTS rule_suppressions (
                canonical_key TEXT PRIMARY KEY,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rule_keywords (
                rule_id INTEGER NOT NULL,
                keyword TEXT NOT NULL,
                normalized_keyword TEXT NOT NULL,
                weight REAL NOT NULL DEFAULT 1,
                PRIMARY KEY(rule_id, normalized_keyword),
                FOREIGN KEY(rule_id)
                    REFERENCES learned_rules(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS rule_keywords_normalized
                ON rule_keywords(normalized_keyword);
            CREATE TABLE IF NOT EXISTS rule_evidence (
                rule_id INTEGER NOT NULL,
                correction_event_id INTEGER NOT NULL,
                event_revision INTEGER NOT NULL,
                committed_text TEXT NOT NULL,
                corrected_text TEXT NOT NULL,
                observed_at REAL NOT NULL,
                PRIMARY KEY(
                    rule_id,
                    correction_event_id,
                    event_revision
                ),
                FOREIGN KEY(rule_id)
                    REFERENCES learned_rules(id) ON DELETE CASCADE,
                FOREIGN KEY(correction_event_id)
                    REFERENCES correction_events(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS reflection_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at REAL NOT NULL,
                completed_at REAL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                event_count INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                response_hash TEXT,
                error_type TEXT
            );
            """,
        )
        _ensure_column(
            database,
            "finalized_history",
            "asr_text",
            "TEXT NOT NULL DEFAULT ''",
        )
        _ensure_column(
            database,
            "finalized_history",
            "polish_textbox_context",
            "TEXT",
        )
        _ensure_column(
            database,
            "finalized_history",
            "polish_history_context_json",
            "TEXT",
        )
        _ensure_column(
            database,
            "correction_events",
            "polish_textbox_context",
            "TEXT",
        )
        _ensure_column(
            database,
            "correction_events",
            "polish_history_context_json",
            "TEXT",
        )
        _ensure_column(
            database,
            "daily_input_stats",
            "delivery_count",
            "INTEGER NOT NULL DEFAULT 0",
        )
        _ensure_column(
            database,
            "daily_input_stats",
            "audio_duration_seconds",
            "REAL NOT NULL DEFAULT 0",
        )
        # Earlier versions did not retain the submitted duration. Preserve the
        # original totals and start this independent counter at zero.
        _ensure_column(
            database,
            "daily_input_stats",
            "submitted_audio_duration_seconds",
            "REAL NOT NULL DEFAULT 0",
        )
        _ensure_column(
            database,
            "learned_rules",
            "manual_override",
            "INTEGER NOT NULL DEFAULT 0",
        )
        _ensure_column(
            database,
            "learned_rules",
            "user_reviewed",
            "INTEGER NOT NULL DEFAULT 0",
        )
        if previous_schema_version < 3:
            _split_rule_line_break_values(database)
        if previous_schema_version < 7:
            # Existing rows without evidence were created manually.
            database.execute(
                "UPDATE learned_rules SET manual_override = 1 WHERE evidence_count = 0"
            )
        if previous_schema_version < 8:
            database.execute("UPDATE learned_rules SET user_reviewed = 1")
        if previous_schema_version < 9:
            _migrate_category_free_rules(database, previous_schema_version)
        database.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )
        tables = _table_names(database)
        database.commit()
        _initialized_tables[resolved] = tables


def _migrate_category_free_rules(
    database: sqlite3.Connection, previous_schema_version: int
) -> None:
    """Copy the old category based tables into the rule schema in one transaction."""
    if (
        database.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'learned_preferences'"
        ).fetchone()
        is None
    ):
        return
    _execute_ddl(
        database,
        """
        CREATE TABLE IF NOT EXISTS preference_keywords (
            preference_id INTEGER NOT NULL,
            keyword TEXT NOT NULL,
            normalized_keyword TEXT NOT NULL,
            weight REAL NOT NULL DEFAULT 1,
            PRIMARY KEY(preference_id, normalized_keyword)
        );
        CREATE TABLE IF NOT EXISTS preference_evidence (
            preference_id INTEGER NOT NULL,
            correction_event_id INTEGER NOT NULL,
            event_revision INTEGER NOT NULL,
            committed_text TEXT NOT NULL,
            corrected_text TEXT NOT NULL,
            observed_at REAL NOT NULL,
            PRIMARY KEY(preference_id, correction_event_id, event_revision)
        );
        CREATE TABLE IF NOT EXISTS preference_suppressions (
            canonical_key TEXT PRIMARY KEY,
            created_at REAL NOT NULL
        );
        """,
    )
    old_columns = {
        str(row["name"])
        for row in database.execute("PRAGMA table_info(learned_preferences)")
    }
    old_rows = database.execute(
        "SELECT * FROM learned_preferences ORDER BY id"
    ).fetchall()
    groups: dict[str, list[sqlite3.Row]] = {}
    for row in old_rows:
        groups.setdefault(_rule_key(str(row["preferred_value"])), []).append(row)
    for key, members in groups.items():
        survivor = members[0]
        survivor_id = int(survivor["id"])
        avoid: list[str] = []
        seen: set[str] = set()
        for member in members:
            try:
                values = json.loads(str(member["avoid_values_json"]))
            except (TypeError, json.JSONDecodeError):
                values = []
            for value in values if isinstance(values, list) else []:
                if not isinstance(value, str):
                    continue
                for part in _split_text_value(value):
                    normalized = _normalize_rule_keyword(part)
                    if normalized and normalized not in seen:
                        seen.add(normalized)
                        avoid.append(part)
        evidence: list[sqlite3.Row] = []
        keywords: dict[str, tuple[str, float]] = {}
        for member in members:
            member_id = int(member["id"])
            evidence.extend(
                database.execute(
                    "SELECT * FROM preference_evidence WHERE preference_id = ?",
                    (member_id,),
                ).fetchall()
            )
            for keyword_row in database.execute(
                "SELECT keyword, weight FROM preference_keywords "
                "WHERE preference_id = ?",
                (member_id,),
            ):
                for value in _split_text_value(str(keyword_row["keyword"])):
                    normalized = _normalize_rule_keyword(value)
                    if _valid_rule_trigger(value):
                        old = keywords.get(normalized)
                        weight = float(keyword_row["weight"])
                        if old is None or weight > old[1]:
                            keywords[normalized] = (value, weight)
        if not keywords:
            for value in avoid:
                if _valid_rule_trigger(value):
                    keywords[_normalize_rule_keyword(value)] = (value, 1.0)
        evidence_keys = {
            (int(item["correction_event_id"]), int(item["event_revision"]))
            for item in evidence
        }
        manual = any(
            bool(member["manual_override"])
            if "manual_override" in old_columns and previous_schema_version >= 7
            else int(member["evidence_count"]) == 0
            for member in members
        )
        reviewed = all(
            bool(member["user_reviewed"])
            if "user_reviewed" in old_columns and previous_schema_version >= 8
            else True
            for member in members
        )
        disabled = any(
            (
                bool(member["manual_override"])
                if "manual_override" in old_columns and previous_schema_version >= 7
                else int(member["evidence_count"]) == 0
            )
            and str(member["status"]) != "active"
            for member in members
        )
        status = "disabled" if disabled or not keywords else "active"
        database.execute(
            "INSERT INTO learned_rules("
            "id, canonical_key, preferred_value, avoid_values_json, confidence, "
            "status, manual_override, user_reviewed, evidence_count, "
            "created_at, updated_at, last_matched_at, match_count) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                survivor_id,
                key,
                str(survivor["preferred_value"]),
                json.dumps(avoid, ensure_ascii=False),
                float(survivor["confidence"]),
                status,
                int(manual),
                int(reviewed),
                len(evidence_keys),
                min(float(item["created_at"]) for item in members),
                max(float(item["updated_at"]) for item in members),
                max(
                    (
                        float(item["last_matched_at"])
                        for item in members
                        if item["last_matched_at"] is not None
                    ),
                    default=None,
                ),
                sum(int(item["match_count"]) for item in members),
            ),
        )
        database.executemany(
            "INSERT INTO rule_keywords(rule_id, keyword, normalized_keyword, weight) "
            "VALUES(?, ?, ?, ?)",
            [
                (survivor_id, value, normalized, weight)
                for normalized, (value, weight) in keywords.items()
            ],
        )
        database.executemany(
            "INSERT OR IGNORE INTO rule_evidence("
            "rule_id, correction_event_id, event_revision, committed_text, "
            "corrected_text, observed_at) VALUES(?, ?, ?, ?, ?, ?)",
            [
                (
                    survivor_id,
                    int(item["correction_event_id"]),
                    int(item["event_revision"]),
                    str(item["committed_text"]),
                    str(item["corrected_text"]),
                    float(item["observed_at"]),
                )
                for item in evidence
            ],
        )
    database.execute(
        "INSERT OR IGNORE INTO rule_suppressions(canonical_key, created_at) "
        "SELECT canonical_key, created_at FROM preference_suppressions"
    )
    active = database.execute(
        "SELECT id, preferred_value, avoid_values_json FROM learned_rules "
        "WHERE status = 'active' ORDER BY created_at, id"
    ).fetchall()
    seen_rules: list[tuple[str, set[str]]] = []
    for row in active:
        preferred = _normalize_rule_keyword(str(row["preferred_value"]))
        avoided_set = {
            _normalize_rule_keyword(str(value))
            for value in json.loads(str(row["avoid_values_json"]))
        }
        if any(
            previous in avoided_set or preferred in previous_avoid
            for previous, previous_avoid in seen_rules
        ):
            database.execute(
                "UPDATE learned_rules SET status = 'pending_conflict' WHERE id = ?",
                (int(row["id"]),),
            )
        else:
            seen_rules.append((preferred, avoided_set))
    for name in (
        "preference_evidence",
        "preference_keywords",
        "preference_suppressions",
        "learned_preferences",
    ):
        database.execute(f"DROP TABLE {name}")


def _rule_key(value: str) -> str:
    payload = json.dumps(
        {"preferred": _normalize_rule_keyword(value)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _valid_rule_trigger(value: str) -> bool:
    normalized = _normalize_rule_keyword(value)
    if not normalized or len(normalized) > 80:
        return False
    if all(
        character.isspace() or unicodedata.category(character).startswith("P")
        for character in normalized
    ):
        return False
    return len(normalized) >= 2 or normalized in {"r", "c"}


def _split_rule_line_break_values(database: sqlite3.Connection) -> None:
    """Repair list values saved as one item by the WinUI CR line separator."""
    rule_rows = database.execute(
        "SELECT id, avoid_values_json FROM learned_rules"
    ).fetchall()
    for row in rule_rows:
        try:
            values = json.loads(str(row["avoid_values_json"]))
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(values, list):
            continue
        repaired = _split_string_values(values)
        if repaired != values:
            database.execute(
                "UPDATE learned_rules SET avoid_values_json = ? WHERE id = ?",
                (json.dumps(repaired, ensure_ascii=False), int(row["id"])),
            )

    keyword_rows = database.execute(
        "SELECT rule_id, keyword, normalized_keyword, weight FROM rule_keywords"
    ).fetchall()
    for row in keyword_rows:
        keyword = str(row["keyword"])
        repaired = _split_text_value(keyword)
        if repaired == [keyword]:
            continue
        database.execute(
            "DELETE FROM rule_keywords WHERE rule_id = ? AND normalized_keyword = ?",
            (int(row["rule_id"]), str(row["normalized_keyword"])),
        )
        database.executemany(
            "INSERT INTO rule_keywords("
            "rule_id, keyword, normalized_keyword, weight) "
            "VALUES(?, ?, ?, ?) "
            "ON CONFLICT(rule_id, normalized_keyword) DO UPDATE SET "
            "keyword = excluded.keyword, weight = MAX(weight, excluded.weight)",
            [
                (
                    int(row["rule_id"]),
                    value,
                    _normalize_rule_keyword(value),
                    float(row["weight"]),
                )
                for value in repaired
                if _normalize_rule_keyword(value)
            ],
        )


def _split_string_values(values: list[object]) -> list[object]:
    repaired: list[object] = []
    for value in values:
        if not isinstance(value, str):
            repaired.append(value)
            continue
        repaired.extend(_split_text_value(value))
    return repaired


def _split_text_value(value: str) -> list[str]:
    if not re.search(r"[\r\n]", value):
        return [value]
    return [part.strip() for part in re.split(r"[\r\n]+", value) if part.strip()]


def _normalize_rule_keyword(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = normalized.translate(
        str.maketrans(
            {
                "‘": "'",
                "’": "'",
                "‛": "'",
                "“": '"',
                "”": '"',
                "„": '"',
                "‐": "-",
                "‑": "-",
                "‒": "-",
                "–": "-",
                "—": "-",
                "―": "-",
            }
        )
    )
    return re.sub(r"\s+", " ", normalized).strip()


def _ensure_column(
    database: sqlite3.Connection,
    table: str,
    column: str,
    declaration: str,
) -> None:
    columns = {
        str(row["name"])
        for row in database.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        database.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def get_app_state(key: str, default: str = "") -> str:
    with connection() as database:
        row = database.execute(
            "SELECT value FROM app_state WHERE key = ?", (key,)
        ).fetchone()
    return str(row["value"]) if row is not None else default


def set_app_state(key: str, value: str) -> None:
    with connection() as database:
        database.execute(
            "INSERT INTO app_state(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "value=excluded.value, updated_at=excluded.updated_at",
            (key, value, time.time()),
        )
        database.commit()


def migration_completed(name: str) -> bool:
    with connection() as database:
        row = database.execute(
            "SELECT value FROM schema_meta WHERE key = ?", (f"migration.{name}",)
        ).fetchone()
    return row is not None and row["value"] == "1"


def mark_migration_completed(name: str) -> None:
    with connection() as database:
        database.execute(
            "INSERT INTO schema_meta(key, value) VALUES(?, '1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'",
            (f"migration.{name}",),
        )
        database.commit()
