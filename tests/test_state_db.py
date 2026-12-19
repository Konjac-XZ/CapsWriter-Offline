import json
import sqlite3
from pathlib import Path
from typing import cast

import pytest

from src.infra import state_db
from src.personalization.store import (
    RuleProposal,
    ReflectionOutcome,
    _legacy_canonical_keys,
    apply_reflection_outcomes,
    get_learned_rules_snapshot,
    lease_due_corrections,
    record_correction,
)


def _create_old_rule_table(database: sqlite3.Connection) -> None:
    database.execute(
        "CREATE TABLE learned_preferences("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "canonical_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, "
        "preferred_value TEXT NOT NULL, avoid_values_json TEXT NOT NULL DEFAULT '[]', "
        "confidence REAL NOT NULL, status TEXT NOT NULL, "
        "manual_override INTEGER NOT NULL DEFAULT 0, "
        "user_reviewed INTEGER NOT NULL DEFAULT 0, "
        "evidence_count INTEGER NOT NULL DEFAULT 0, "
        "created_at REAL NOT NULL, updated_at REAL NOT NULL, "
        "last_matched_at REAL, match_count INTEGER NOT NULL DEFAULT 0)"
    )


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
    assert "delivery_count" in daily_input_columns
    assert "submitted_audio_duration_seconds" in daily_input_columns


@pytest.mark.parametrize("cached", [False, True])
def test_newer_schema_rejected_before_any_writes(monkeypatch, tmp_path, cached):
    path = tmp_path / "future.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    if cached:
        with state_db.connection():
            pass
    with sqlite3.connect(path) as database:
        database.execute("PRAGMA journal_mode=DELETE")
        database.execute(
            "CREATE TABLE IF NOT EXISTS schema_meta(key TEXT PRIMARY KEY, value TEXT)"
        )
        database.execute(
            "INSERT OR REPLACE INTO schema_meta VALUES('schema_version', ?)",
            (str(state_db.SCHEMA_VERSION + 1),),
        )
        database.execute("CREATE TABLE future_settings(name TEXT)")
        database.execute("INSERT INTO future_settings VALUES('preserve')")
    database.close()
    before = path.read_bytes()
    with pytest.raises(sqlite3.DatabaseError, match="Unsupported CapsWriter schema"):
        with state_db.connection():
            pytest.fail("A newer schema must not be exposed to old code")
    assert path.read_bytes() == before


def test_failed_conversion_rolls_back_tables_and_data(monkeypatch, tmp_path):
    path = tmp_path / "legacy.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    with sqlite3.connect(path) as database:
        database.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT)")
        database.execute("INSERT INTO schema_meta VALUES('schema_version','8')")
    database.close()

    def fail_after_write(connection, version):
        assert version == 8
        connection.execute("UPDATE schema_meta SET value='bad'")
        raise RuntimeError("conversion interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(state_db, "_migrate_category_free_rules", fail_after_write)
        with pytest.raises(RuntimeError, match="conversion interrupted"):
            with state_db.connection():
                pytest.fail("Migration should have failed")
    with sqlite3.connect(path) as database:
        assert database.execute("SELECT value FROM schema_meta").fetchone() == ("8",)
        assert not database.execute(
            "SELECT 1 FROM sqlite_master WHERE name='learned_rules'"
        ).fetchone()
    database.close()
    with state_db.connection() as database:
        assert state_db._schema_state(database)[0] == state_db.SCHEMA_VERSION


def test_replaced_database_at_cached_path_recreates_missing_tables(
    monkeypatch, tmp_path
):
    path = tmp_path / "capswriter.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    state_db.set_app_state("old", "discarded")
    replacement = tmp_path / "replacement.db"
    with sqlite3.connect(replacement) as database:
        database.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT)")
        database.execute(
            "INSERT INTO schema_meta VALUES('schema_version', ?)",
            (str(state_db.SCHEMA_VERSION),),
        )
    database.close()
    replacement.replace(path)
    state_db.set_app_state("new", "stored")
    assert state_db.get_app_state("new") == "stored"


def test_migration_marker_is_persistent(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")

    assert state_db.migration_completed("legacy") is False
    state_db.mark_migration_completed("legacy")
    assert state_db.migration_completed("legacy") is True


def test_daily_duration_upgrade_preserves_original_total(monkeypatch, tmp_path: Path):
    from src.infra import daily_input_stats
    from datetime import date

    path = tmp_path / "state.db"
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE daily_input_stats (day TEXT PRIMARY KEY, "
            "character_count INTEGER NOT NULL, last_logged_count INTEGER NOT NULL, "
            "audio_duration_seconds REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL)"
        )
        database.execute(
            "INSERT INTO daily_input_stats VALUES('2026-11-07', 100, 0, 60, 0)"
        )
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    monkeypatch.setattr(
        daily_input_stats, "state_file_path", lambda: tmp_path / "old.json"
    )
    today = date(2026, 11, 7)
    assert daily_input_stats.get_today_input_usage(today=today) == (100, 60.0, 0.0, 0)
    daily_input_stats.record_input_characters(
        "新增",
        audio_duration_seconds=6.0,
        submitted_audio_duration_seconds=1.0,
        today=today,
    )
    assert daily_input_stats.get_today_input_usage(today=today) == (102, 66.0, 1.0, 1)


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
        _create_old_rule_table(database)
        database.execute(
            "INSERT INTO learned_preferences("
            "canonical_key, kind, preferred_value, confidence, status, "
            "evidence_count, created_at, updated_at) "
            "VALUES('manual', 'terminology', 'CapsWriter', 1, 'candidate', 0, 1, 1)"
        )

    with state_db.connection() as database:
        row = database.execute(
            "SELECT id, manual_override, user_reviewed, status FROM learned_rules "
            "WHERE preferred_value = 'CapsWriter'"
        ).fetchone()
        suppression_table = database.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'rule_suppressions'"
        ).fetchone()

    assert row["manual_override"] == 1
    assert row["user_reviewed"] == 1
    assert row["status"] == "disabled"
    assert suppression_table is not None


def test_review_migration_marks_existing_rows_once(monkeypatch, tmp_path: Path):
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        database.execute("INSERT INTO schema_meta VALUES('schema_version', '7')")
        _create_old_rule_table(database)
        database.execute(
            "INSERT INTO learned_preferences("
            "canonical_key, kind, preferred_value, confidence, status, "
            "created_at, updated_at) "
            "VALUES('existing', 'terminology', 'CapsWriter', 1, 'active', 1, 1)"
        )
        database.commit()

    with state_db.connection() as database:
        reviewed = database.execute(
            "SELECT user_reviewed FROM learned_rules WHERE preferred_value = 'CapsWriter'"
        ).fetchone()[0]
        assert reviewed == 1
        database.execute(
            "UPDATE learned_rules SET user_reviewed = 0 WHERE preferred_value = 'CapsWriter'"
        )
        database.commit()

    state_db._initialized_tables.pop(path.resolve(), None)
    with state_db.connection() as database:
        reviewed = database.execute(
            "SELECT user_reviewed FROM learned_rules WHERE preferred_value = 'CapsWriter'"
        ).fetchone()[0]
        assert reviewed == 0


def test_schema_upgrade_splits_preference_values_saved_with_cr(
    monkeypatch, tmp_path: Path
):
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)

    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        database.execute("INSERT INTO schema_meta VALUES('schema_version', '2')")
        _create_old_rule_table(database)
        database.execute(
            "CREATE TABLE preference_keywords("
            "preference_id INTEGER, keyword TEXT, normalized_keyword TEXT, "
            "weight REAL, PRIMARY KEY(preference_id, normalized_keyword))"
        )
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
        database.commit()

    with state_db.connection() as database:
        avoid_values = json.loads(
            database.execute(
                "SELECT avoid_values_json FROM learned_rules WHERE id = ?",
                (preference_id,),
            ).fetchone()[0]
        )
        keywords = [
            row[0]
            for row in database.execute(
                "SELECT keyword FROM rule_keywords "
                "WHERE rule_id = ? ORDER BY normalized_keyword",
                (preference_id,),
            ).fetchall()
        ]
        schema_version = database.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()[0]

    assert avoid_values == ["DNS mask", "DNSMask"]
    assert keywords == ["DNS mask", "DNSMask"]
    assert schema_version == str(state_db.SCHEMA_VERSION)


def test_category_free_migration_merges_evidence_and_preserves_manual_state(
    monkeypatch, tmp_path: Path
):
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db, "database_path", lambda: path)
    with state_db.connection() as database:
        _create_old_rule_table(database)
        database.execute(
            "CREATE TABLE preference_keywords("
            "preference_id INTEGER, keyword TEXT, normalized_keyword TEXT, "
            "weight REAL, PRIMARY KEY(preference_id, normalized_keyword))"
        )
        database.execute(
            "CREATE TABLE preference_evidence("
            "preference_id INTEGER, correction_event_id INTEGER, event_revision INTEGER, "
            "committed_text TEXT, corrected_text TEXT, observed_at REAL, "
            "PRIMARY KEY(preference_id, correction_event_id, event_revision))"
        )
        database.execute(
            "CREATE TABLE preference_suppressions(canonical_key TEXT PRIMARY KEY, created_at REAL)"
        )
        for event_id in (1, 2):
            database.execute(
                "INSERT INTO correction_events("
                "id, session_id, committed_text, corrected_text, first_observed_at, "
                "last_observed_at) VALUES(?, ?, 'Type Script', 'TypeScript', 1, 1)",
                (event_id, f"legacy-{event_id}"),
            )
        for rule_id, kind, preferred, avoid, status, manual, reviewed, matches in (
            (10, "spelling", "TypeScript", "Type Script", "candidate", 0, 1, 3),
            (11, "style", "typescript", "TypeS cript", "candidate", 0, 0, 4),
            (12, "style", "简短表达", "冗长表达", "candidate", 1, 1, 2),
            (13, "terminology", "Type Script", "TypeScript", "active", 0, 1, 1),
        ):
            database.execute(
                "INSERT INTO learned_preferences("
                "id, canonical_key, kind, preferred_value, avoid_values_json, "
                "confidence, status, manual_override, user_reviewed, evidence_count, "
                "created_at, updated_at, match_count) "
                "VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rule_id,
                    f"old-{rule_id}",
                    kind,
                    preferred,
                    json.dumps([avoid], ensure_ascii=False),
                    status,
                    manual,
                    reviewed,
                    1 if rule_id in (10, 11) else 0,
                    rule_id,
                    rule_id,
                    matches,
                ),
            )
            database.execute(
                "INSERT INTO preference_keywords VALUES(?, ?, ?, 1)",
                (rule_id, avoid, avoid.lower()),
            )
        for rule_id, event_id in ((10, 1), (11, 2)):
            database.execute(
                "INSERT INTO preference_evidence VALUES(?, ?, 1, 'Type Script', "
                "'TypeScript', 1)",
                (rule_id, event_id),
            )
        database.execute(
            "INSERT INTO preference_suppressions VALUES(?, 1)",
            (_legacy_canonical_keys("DeletedRule")[0],),
        )
        database.execute(
            "UPDATE schema_meta SET value = '8' WHERE key = 'schema_version'"
        )
        database.commit()
    state_db._initialized_tables.pop(path.resolve(), None)

    snapshot = get_learned_rules_snapshot()
    items = {
        item["preferred_value"]: item
        for item in cast(list[dict[str, object]], snapshot["items"])
    }
    assert snapshot["total"] == 3
    assert items["TypeScript"]["id"] == 10
    assert items["TypeScript"]["status"] == "active"
    assert items["TypeScript"]["evidence_count"] == 2
    assert items["TypeScript"]["match_count"] == 7
    assert items["TypeScript"]["user_reviewed"] is False
    assert set(cast(list[str], items["TypeScript"]["keywords"])) == {
        "Type Script",
        "TypeS cript",
    }
    assert items["简短表达"]["status"] == "disabled"
    assert items["Type Script"]["status"] == "pending_conflict"
    with state_db.connection() as database:
        assert "kind" not in {
            row["name"] for row in database.execute("PRAGMA table_info(learned_rules)")
        }
        assert (
            database.execute("SELECT COUNT(*) FROM rule_suppressions").fetchone()[0]
            == 1
        )
        assert (
            database.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'learned_preferences'"
            ).fetchone()
            is None
        )
    assert record_correction(
        session_id="suppressed-after-migration",
        asr_text="Deleted Rule",
        committed_text="Deleted Rule",
        corrected_text="DeletedRule",
        observed_at=100,
    )
    event = lease_due_corrections(now=101, settle_seconds=0)[0]
    assert apply_reflection_outcomes(
        [event],
        [
            ReflectionOutcome(
                event.id,
                event.event_revision,
                "rule",
                RuleProposal("DeletedRule", ("Deleted Rule",), ()),
            )
        ],
        now=102,
    ) == (1, 0, 0)
    assert get_learned_rules_snapshot()["total"] == 3
