import json
import sqlite3
from pathlib import Path

from src.infra import state_db


def test_app_state_round_trip_and_schema_initialization(monkeypatch, tmp_path: Path):
    path = tmp_path / "State" / "capswriter.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)

    state_db.set_app_state("example", "中文值")

    assert state_db.get_app_state("example") == "中文值"
    with state_db.connection() as database:
        assert database.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert database.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()["value"] == str(state_db.SCHEMA_VERSION)
        finalized_columns = {
            row["name"]
            for row in database.execute("PRAGMA table_info(finalized_history)")
        }
        correction_columns = {
            row["name"]
            for row in database.execute("PRAGMA table_info(correction_events)")
        }
        daily_input_columns = {
            row["name"]
            for row in database.execute("PRAGMA table_info(daily_input_stats)")
        }
    assert "polish_textbox_context" in finalized_columns
    assert "polish_textbox_context" in correction_columns
    assert "polish_history_context_json" in finalized_columns
    assert "polish_history_context_json" in correction_columns
    assert "audio_duration_seconds" in daily_input_columns


def test_migration_marker_is_persistent(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")

    assert state_db.migration_completed("legacy") is False
    state_db.mark_migration_completed("legacy")
    assert state_db.migration_completed("legacy") is True


def test_schema_upgrade_protects_existing_manual_only_preferences(
    monkeypatch, tmp_path: Path
):
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        database.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', '6')"
        )
        database.execute(
            "CREATE TABLE learned_preferences("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "canonical_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, "
            "preferred_value TEXT NOT NULL, "
            "avoid_values_json TEXT NOT NULL DEFAULT '[]', "
            "confidence REAL NOT NULL, status TEXT NOT NULL, "
            "evidence_count INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL, updated_at REAL NOT NULL, "
            "last_matched_at REAL, match_count INTEGER NOT NULL DEFAULT 0)"
        )
        database.execute(
            "INSERT INTO learned_preferences("
            "canonical_key, kind, preferred_value, confidence, status, "
            "evidence_count, created_at, updated_at) "
            "VALUES('manual', 'terminology', 'CapsWriter', 1, 'candidate', 0, 1, 1)"
        )

    with state_db.connection() as database:
        row = database.execute(
            "SELECT manual_override, user_reviewed FROM learned_preferences "
            "WHERE canonical_key = 'manual'"
        ).fetchone()
        suppression_table = database.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'preference_suppressions'"
        ).fetchone()

    assert row["manual_override"] == 1
    assert row["user_reviewed"] == 1
    assert suppression_table is not None


def test_review_migration_marks_existing_rows_once(monkeypatch, tmp_path: Path):
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    with state_db.connection() as database:
        database.execute(
            "INSERT INTO learned_preferences("
            "canonical_key, kind, preferred_value, confidence, status, "
            "created_at, updated_at) "
            "VALUES('existing', 'terminology', 'CapsWriter', 1, 'active', 1, 1)"
        )
        database.execute(
            "UPDATE schema_meta SET value = '7' WHERE key = 'schema_version'"
        )
        database.commit()

    state_db._initialized_paths.discard(path.resolve())
    with state_db.connection() as database:
        reviewed = database.execute(
            "SELECT user_reviewed FROM learned_preferences WHERE canonical_key = 'existing'"
        ).fetchone()[0]
        assert reviewed == 1
        database.execute(
            "UPDATE learned_preferences SET user_reviewed = 0 WHERE canonical_key = 'existing'"
        )
        database.commit()

    state_db._initialized_paths.discard(path.resolve())
    with state_db.connection() as database:
        reviewed = database.execute(
            "SELECT user_reviewed FROM learned_preferences WHERE canonical_key = 'existing'"
        ).fetchone()[0]
        assert reviewed == 0


def test_schema_upgrade_splits_preference_values_saved_with_cr(
    monkeypatch, tmp_path: Path
):
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)

    with state_db.connection() as database:
        cursor = database.execute(
            "INSERT INTO learned_preferences("
            "canonical_key, kind, preferred_value, avoid_values_json, confidence, "
            "status, evidence_count, created_at, updated_at) "
            "VALUES('legacy', 'terminology', 'dnsmasq', ?, 1, 'active', 1, 1, 1)",
            (json.dumps(["DNS mask\rDNSMask"], ensure_ascii=False),),
        )
        preference_id = int(cursor.lastrowid or 0)
        database.execute(
            "INSERT INTO preference_keywords("
            "preference_id, keyword, normalized_keyword, weight) "
            "VALUES(?, ?, ?, 1)",
            (preference_id, "DNS mask\rDNSMask", "dns mask dnsmask"),
        )
        database.execute(
            "UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'"
        )
        database.commit()

    state_db._initialized_paths.discard(path.resolve())
    with state_db.connection() as database:
        avoid_values = json.loads(
            database.execute(
                "SELECT avoid_values_json FROM learned_preferences WHERE id = ?",
                (preference_id,),
            ).fetchone()[0]
        )
        keywords = [
            row[0]
            for row in database.execute(
                "SELECT keyword FROM preference_keywords "
                "WHERE preference_id = ? ORDER BY normalized_keyword",
                (preference_id,),
            ).fetchall()
        ]
        schema_version = database.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]

    assert avoid_values == ["DNS mask", "DNSMask"]
    assert keywords == ["DNS mask", "DNSMask"]
    assert schema_version == str(state_db.SCHEMA_VERSION)
