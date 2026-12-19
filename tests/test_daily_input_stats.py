from datetime import date, timedelta
from pathlib import Path

from src.infra import daily_input_stats, state_db


class _Logger:
    def __init__(self) -> None:
        self.messages: list[tuple[str, tuple[object, ...]]] = []

    def info(self, message: str, *args: object) -> None:
        self.messages.append((message, args))


def test_record_input_characters_persists_today_and_logs_each_interval(
    monkeypatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "State" / "daily_input.json"
    monkeypatch.setattr(daily_input_stats, "state_file_path", lambda: state_path)
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")
    logger = _Logger()
    today = date(2026, 7, 15)

    assert (
        daily_input_stats.record_input_characters(
            "你好ab",
            audio_duration_seconds=2.0,
            submitted_audio_duration_seconds=1.5,
            log_interval=3,
            today=today,
            logger=logger,
        )
        == 3
    )
    assert (
        daily_input_stats.record_input_characters(
            "c d e",
            audio_duration_seconds=3.0,
            log_interval=3,
            today=today,
            logger=logger,
        )
        == 6
    )
    assert daily_input_stats.get_today_input_count(today=today) == 6
    assert daily_input_stats.get_today_input_stats(today=today) == (6, 5.0)
    assert daily_input_stats.record_input_characters("", today=today) == 6
    assert daily_input_stats.get_today_input_usage(today=today) == (6, 5.0, 4.5, 2)
    assert [args for _, args in logger.messages] == [(3,), (6,)]


def test_daily_count_resets_when_the_date_changes(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "State" / "daily_input.json"
    monkeypatch.setattr(daily_input_stats, "state_file_path", lambda: state_path)
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")
    yesterday = date(2026, 7, 14)
    today = yesterday + timedelta(days=1)

    daily_input_stats.record_input_characters("abc", today=yesterday)

    assert daily_input_stats.get_today_input_count(today=today) == 0
    assert daily_input_stats.get_today_input_stats(today=today) == (0, 0.0)
    assert daily_input_stats.get_today_input_usage(today=today) == (0, 0.0, 0.0, 0)
    assert daily_input_stats.record_input_characters("中", today=today) == 1
    assert daily_input_stats.get_today_input_usage(today=today) == (1, 0.0, 0.0, 1)


def test_corrupt_state_is_treated_as_empty(monkeypatch, tmp_path: Path) -> None:
    state_path = tmp_path / "daily_input.json"
    state_path.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(daily_input_stats, "state_file_path", lambda: state_path)
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")

    assert daily_input_stats.record_input_characters("ab", today=date(2026, 7, 15)) == 1


def test_storage_failure_preserves_last_known_count(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")
    today = date(2026, 8, 13)
    assert (
        daily_input_stats.record_input_characters(
            "已有五字",
            audio_duration_seconds=6.0,
            submitted_audio_duration_seconds=2.0,
            today=today,
        )
        == 4
    )

    def fail_connection():
        raise OSError("database unavailable")

    monkeypatch.setattr(state_db, "connection", fail_connection)

    assert daily_input_stats.get_today_input_count(today=today) == 4
    assert daily_input_stats.record_input_characters("不会伪造", today=today) == 4
    assert daily_input_stats.get_today_input_usage(today=today) == (4, 6.0, 2.0, 1)


def test_initial_storage_failure_reports_unknown_instead_of_fake_zero(
    monkeypatch,
) -> None:
    today = date(2030, 1, 2)
    daily_input_stats._last_known_usage.pop(today.isoformat(), None)

    def fail_connection():
        raise OSError("database unavailable")

    monkeypatch.setattr(state_db, "connection", fail_connection)

    assert daily_input_stats.get_today_input_count(today=today) is None
    assert daily_input_stats.get_today_input_stats(today=today) is None
    assert daily_input_stats.record_input_characters("未保存", today=today) is None
