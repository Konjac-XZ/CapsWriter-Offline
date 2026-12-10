from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, cast

import pytest

from src.infra import runtime_logging


_CAPTURED_RECORDS: dict[int, list[Mapping[str, object]]] = {}


@pytest.fixture
def logging_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    logger = logging.getLogger("capswriter")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    active = runtime_logging._active_session
    if active is not None:
        active.close()
    monkeypatch.setattr(runtime_logging, "_active_session", None)
    monkeypatch.setenv("CAPSWRITER_LOG_DIR", str(tmp_path / "Logs"))
    monkeypatch.delenv(runtime_logging.LOG_LEVEL_ENV, raising=False)
    monkeypatch.delenv(runtime_logging.GUI_LOG_LEVEL_ENV, raising=False)
    monkeypatch.delenv(runtime_logging.FILE_LOG_LEVEL_ENV, raising=False)
    session = runtime_logging.configure_runtime_logging("core")
    captured: list[Mapping[str, object]] = []
    _CAPTURED_RECORDS[id(session)] = captured
    session.set_record_listener(captured.append)
    yield session
    session.close()
    _CAPTURED_RECORDS.pop(id(session), None)


def _records(session: runtime_logging.LoggingSession) -> list[dict[str, object]]:
    return [dict(record) for record in _CAPTURED_RECORDS[id(session)]]


def test_jsonl_is_disabled_and_text_keeps_record_identity(logging_session) -> None:
    event_id = runtime_logging.log_event(
        logging_session.logger,
        "WARNING",
        "test.warning",
        "first\nsecond",
        attempt=2,
    )

    record = _records(logging_session)[-1]
    text = logging_session.current_text_path.read_text(encoding="utf-8")
    assert record["schema_version"] == 1
    assert record["run_id"] == logging_session.run_id
    assert record["event_id"] == event_id
    assert record["event"] == "test.warning"
    assert record["fields"] == {"attempt": 2}
    assert f"event_id={event_id}" in text
    assert "first\\nsecond" in text
    assert len(text.splitlines()) == len(_records(logging_session)) + 1
    assert not logging_session.current_jsonl_path.exists()
    assert logging_session.health["jsonl"].state == "disabled"


def test_record_listener_receives_persisted_canonical_record(logging_session) -> None:
    observed: list[Mapping[str, object]] = []
    logging_session.set_record_listener(observed.append)

    event_id = runtime_logging.log_event(
        logging_session.logger,
        "INFO",
        "test.forwarded",
        "visible in GUI",
        provider_id="xiaomi",
    )

    assert observed[-1]["event_id"] == event_id
    assert "event=test.forwarded" in logging_session.current_text_path.read_text(
        encoding="utf-8"
    )


def test_log_event_can_persist_without_forwarding_to_gui(logging_session) -> None:
    observed: list[Mapping[str, object]] = []
    logging_session.set_record_listener(observed.append)

    event_id = runtime_logging.log_event(
        logging_session.logger,
        "WARNING",
        "test.direct_gui_event",
        "sent separately to GUI",
        forward_to_gui=False,
    )

    assert observed == []
    assert f"event_id={event_id}" in logging_session.current_text_path.read_text(
        encoding="utf-8"
    )


def test_gui_and_file_thresholds_filter_independently(logging_session) -> None:
    observed: list[Mapping[str, object]] = []
    logging_session.set_record_listener(observed.append)
    runtime_logging.set_runtime_gui_log_level("DEBUG")
    runtime_logging.set_runtime_file_log_level("WARNING")
    persisted_before = len(
        logging_session.current_text_path.read_text(encoding="utf-8").splitlines()
    )

    runtime_logging.log_event(
        logging_session.logger,
        "DEBUG",
        "test.gui_only",
        "forward only",
    )
    runtime_logging.log_event(
        logging_session.logger,
        "WARNING",
        "test.both_outputs",
        "forward and persist",
    )

    assert [record["event"] for record in observed[-2:]] == [
        "test.gui_only",
        "test.both_outputs",
    ]
    text = logging_session.current_text_path.read_text(encoding="utf-8")
    assert len(text.splitlines()) == persisted_before + 1
    assert "event=test.gui_only" not in text
    assert "event=test.both_outputs" in text

    observed.clear()
    runtime_logging.set_runtime_gui_log_level("ERROR")
    runtime_logging.set_runtime_file_log_level("DEBUG")
    runtime_logging.log_event(
        logging_session.logger,
        "DEBUG",
        "test.file_only",
        "persist only",
    )

    assert observed == []
    assert "event=test.file_only" in logging_session.current_text_path.read_text(
        encoding="utf-8"
    )


def test_exception_preserves_empty_message_stack_and_cause(logging_session) -> None:
    try:
        try:
            raise OSError("")
        except OSError as cause:
            raise RuntimeError("") from cause
    except RuntimeError as exc:
        event_id = runtime_logging.log_exception(
            logging_session.logger,
            logging.ERROR,
            "test.failed",
            "Operation failed",
            exc,
        )

    record = _records(logging_session)[-1]
    exception = cast(dict[str, Any], record["exception"])
    assert record["event_id"] == event_id
    assert exception["type"] == "builtins.RuntimeError"
    assert exception["message"] == "<no message>"
    assert "RuntimeError" in exception["stack"]
    assert exception["chain"][0]["relation"] == "cause"
    assert exception["chain"][0]["type"] == "builtins.OSError"
    assert exception["chain"][0]["message"] == "<no message>"


def test_contextvars_are_nested_and_restored(logging_session) -> None:
    with runtime_logging.bind_diagnostic_context(task_id="task-1", provider_id="p"):
        with runtime_logging.bind_diagnostic_context(request_id="request-1"):
            runtime_logging.log_event(
                logging_session.logger, "INFO", "test.context", "context"
            )
        runtime_logging.log_event(
            logging_session.logger, "INFO", "test.context_after", "after"
        )

    nested, restored = _records(logging_session)[-2:]
    assert nested["fields"] == {
        "task_id": "task-1",
        "provider_id": "p",
        "request_id": "request-1",
    }
    assert restored["fields"] == {"task_id": "task-1", "provider_id": "p"}


def test_oversized_event_remains_valid_and_marks_truncation(
    logging_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_logging, "MAX_EVENT_BYTES", 2048)
    runtime_logging.log_event(
        logging_session.logger,
        "INFO",
        "test.large",
        "测" * 20_000,
        payload="y" * 20_000,
    )

    record = _records(logging_session)[-1]
    assert record["truncated"] is True
    assert cast(int, record["original_utf8_bytes"]) > 2048
    assert logging_session.current_text_path.read_text(encoding="utf-8")
    assert not logging_session.current_jsonl_path.exists()


def test_rollover_creates_next_text_segment_without_jsonl(
    logging_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_logging, "MAX_LOG_BYTES", 1200)
    for index in range(20):
        runtime_logging.log_event(
            logging_session.logger,
            "INFO",
            "test.rollover",
            f"event {index} " + "x" * 250,
        )

    paths = {path.name for path in logging_session.session_directory.iterdir()}
    assert "events.s0000.log" in paths
    assert "events.s0001.log" in paths
    assert not any(name.endswith(".jsonl") for name in paths)
    assert not any(name.endswith(".1") for name in paths)


def _make_closed_session(root: Path, name: str, size: int, age_days: int) -> Path:
    path = root / name
    path.mkdir()
    (path / "events.s0000.jsonl").write_bytes(b"x" * size)
    (path / "events.s0000.log").write_bytes(b"x" * size)
    marker = path / "session.closed.json"
    marker.write_text("{}", encoding="utf-8")
    timestamp = datetime.now(UTC).timestamp() - age_days * 86400
    os.utime(marker, (timestamp, timestamp))
    return path


def test_due_retention_does_not_block_log_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scan_started = threading.Event()
    release_scan = threading.Event()
    scan_finished = threading.Event()
    written = threading.Event()

    def slow_retention(_root: Path) -> bool:
        scan_started.set()
        release_scan.wait()
        scan_finished.set()
        return True

    monkeypatch.setattr(runtime_logging, "cleanup_log_retention", slow_retention)
    handler = runtime_logging.StructuredSessionHandler(
        component="test",
        run_id="test",
        root_directory=tmp_path,
        session_directory=tmp_path,
        gui_level=logging.CRITICAL,
        file_level=logging.INFO,
    )
    handler._last_retention = float("-inf")
    logger = logging.Logger("test.retention")
    logger.addHandler(handler)

    def write_records() -> None:
        logger.warning("triggers retention")
        if scan_started.wait(5):
            logger.warning("writes during retention")
            written.set()

    writer = threading.Thread(target=write_records)
    writer.start()
    try:
        assert scan_started.wait(5)
        assert written.wait(5)
        assert "writes during retention" in handler.text_path.read_text(
            encoding="utf-8"
        )
    finally:
        release_scan.set()
        writer.join(timeout=5)
        handler.close()
        scan_finished.wait(5)


def test_retention_removes_expired_closed_session_and_preserves_unknown(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Logs"
    root.mkdir()
    expired = _make_closed_session(
        root,
        "core_20260101T000000.000Z_p1_r" + "a" * 32,
        128,
        10,
    )
    protected = _make_closed_session(
        root,
        "core_20260102T000000.000Z_p2_r" + "b" * 32,
        128,
        10,
    )
    (protected / "operator-notes.txt").write_text("keep", encoding="utf-8")

    assert runtime_logging.cleanup_log_retention(
        root,
        now=datetime.now(UTC),
        max_age=timedelta(days=7),
        max_bytes=10_000,
        low_water_bytes=8_000,
    )
    assert not expired.exists()
    assert protected.exists()
    assert (protected / "operator-notes.txt").is_file()


def test_retention_recognizes_compact_and_hyphenated_session_ids(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Logs"
    root.mkdir()
    compact = _make_closed_session(
        root,
        "core_20260101T000000.000Z_p1_r" + "a" * 32,
        128,
        10,
    )
    hyphenated = _make_closed_session(
        root,
        "tip_20260101T000000.000Z_p2_raaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        128,
        10,
    )

    assert runtime_logging.cleanup_log_retention(root, now=datetime.now(UTC))
    assert not compact.exists()
    assert not hyphenated.exists()


def test_retention_reclaims_inactive_orphan_but_preserves_live_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Logs"
    root.mkdir()
    orphan = root / (
        "tip_20260101T000000.000Z_p1_raaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    )
    live = root / ("core_20260101T000000.000Z_p2_r" + "b" * 32)
    for session in (orphan, live):
        session.mkdir()
        (session / "session.lock").write_bytes(b"")
        (session / "events.s0000.log").write_bytes(b"x" * 256)

    monkeypatch.setattr(
        runtime_logging,
        "_session_is_inactive",
        lambda session: session == orphan,
    )

    assert runtime_logging.cleanup_log_retention(
        root,
        now=datetime.now(UTC) + timedelta(seconds=1),
        max_age=timedelta(0),
        max_bytes=10_000,
        low_water_bytes=8_000,
    )
    assert not orphan.exists()
    assert live.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows lease sharing contract")
def test_session_lease_distinguishes_live_and_inactive_session(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    lock = runtime_logging._open_append_text(session / "session.lock")
    try:
        assert not runtime_logging._session_is_inactive(session)
    finally:
        lock.close()

    assert runtime_logging._session_is_inactive(session)


def test_one_sink_failure_does_not_rollback_other_sink(
    logging_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = logging_session.handler._open_channel

    def fail_text(channel: str):
        if channel == "text":
            raise OSError("text unavailable")
        return original(channel)

    logging_session.handler._text_stream.close()
    logging_session.handler._text_stream = None
    monkeypatch.setattr(logging_session.handler, "_open_channel", fail_text)
    runtime_logging.log_event(
        logging_session.logger, "ERROR", "test.partial_sink", "still canonical"
    )

    assert logging_session.health["jsonl"].state == "disabled"
    assert logging_session.health["text"].state == "degraded"


def test_processes_create_independent_sessions(tmp_path: Path) -> None:
    root = tmp_path / "Logs"
    script = """
from src.infra.runtime_logging import configure_runtime_logging, log_event
session = configure_runtime_logging('worker')
log_event(session.logger, 'INFO', 'worker.ready', 'ready')
session.close()
"""
    environment = os.environ.copy()
    environment["CAPSWRITER_LOG_DIR"] = str(root)
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=Path(__file__).parents[1],
            env=environment,
        )
        for _ in range(4)
    ]
    assert [process.wait(timeout=10) for process in processes] == [0, 0, 0, 0]

    sessions = [path for path in root.iterdir() if path.is_dir()]
    assert len(sessions) == 4
    run_ids: set[str] = set()
    for session in sessions:
        text = (session / "events.s0000.log").read_text(encoding="utf-8")
        assert "seq=1" in text
        assert "seq=2" in text
        assert "event=worker.ready" in text
        assert not any(session.glob("*.jsonl"))
        run_ids.add(session.name.rsplit("_r", maxsplit=1)[-1])
        assert (session / "session.closed.json").is_file()
    assert len(run_ids) == 4
