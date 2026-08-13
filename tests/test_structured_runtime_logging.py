from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, cast

import pytest

from src.infra import runtime_logging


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
    session = runtime_logging.configure_runtime_logging("core")
    yield session
    session.close()


def _records(session: runtime_logging.LoggingSession) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in session.current_jsonl_path.read_text(encoding="utf-8").splitlines()
    ]


def test_jsonl_and_text_share_record_identity(logging_session) -> None:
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
    assert len(text.splitlines()) == len(_records(logging_session))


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

    persisted = _records(logging_session)[-1]
    assert observed[-1] == persisted
    assert observed[-1]["event_id"] == event_id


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

    payload = logging_session.current_jsonl_path.read_bytes().splitlines()[-1]
    record = json.loads(payload)
    assert len(payload) < 2048
    assert record["truncated"] is True
    assert record["original_utf8_bytes"] > 2048
    assert logging_session.current_text_path.read_text(encoding="utf-8")


def test_rollover_creates_next_pair_without_renaming(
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
    assert "events.s0000.jsonl" in paths
    assert "events.s0000.log" in paths
    assert "events.s0001.jsonl" in paths
    assert "events.s0001.log" in paths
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

    assert _records(logging_session)[-1]["event"] == "test.partial_sink"
    assert logging_session.health["jsonl"].state == "healthy"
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
        records = [
            json.loads(line)
            for line in (session / "events.s0000.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert [record["sequence"] for record in records] == [1, 2]
        assert records[-1]["event"] == "worker.ready"
        run_ids.add(records[-1]["run_id"])
        assert (session / "session.closed.json").is_file()
    assert len(run_ids) == 4
