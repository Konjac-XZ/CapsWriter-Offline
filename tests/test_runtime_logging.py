import logging
import os
from pathlib import Path

import pytest

from src.infra import runtime_logging


def test_trace_level_is_registered_and_configurable() -> None:
    assert logging.getLevelName(runtime_logging.TRACE_LEVEL) == "TRACE"
    assert runtime_logging.configured_log_level({}) == logging.INFO
    assert (
        runtime_logging.configured_log_level({"CAPSWRITER_LOG_LEVEL": "trace"})
        == runtime_logging.TRACE_LEVEL
    )
    assert (
        runtime_logging.configured_log_level({"CAPSWRITER_LOG_LEVEL": "invalid"})
        == logging.INFO
    )
    assert (
        runtime_logging.configured_gui_log_level({"CAPSWRITER_LOG_LEVEL": "warning"})
        == logging.WARNING
    )
    assert (
        runtime_logging.configured_file_log_level(
            {
                "CAPSWRITER_LOG_LEVEL": "warning",
                "CAPSWRITER_FILE_LOG_LEVEL": "debug",
            }
        )
        == logging.DEBUG
    )


def test_runtime_log_level_can_be_switched_immediately() -> None:
    logger = logging.getLogger("capswriter")
    previous_level = logger.level
    previous_environment_level = os.environ.get(runtime_logging.LOG_LEVEL_ENV)
    previous_gui_level = os.environ.get(runtime_logging.GUI_LOG_LEVEL_ENV)
    previous_file_level = os.environ.get(runtime_logging.FILE_LOG_LEVEL_ENV)
    try:
        assert runtime_logging.set_runtime_log_level("trace") == "TRACE"
        assert logger.level == runtime_logging.TRACE_LEVEL
        assert runtime_logging.get_runtime_log_level() == "TRACE"
        assert runtime_logging.set_runtime_log_level("WARNING") == "WARNING"
        assert logger.level == logging.WARNING
        assert runtime_logging.get_runtime_log_level() == "WARNING"
        assert os.environ[runtime_logging.LOG_LEVEL_ENV] == "WARNING"
        with pytest.raises(ValueError, match="unsupported log level"):
            runtime_logging.set_runtime_log_level("verbose")
        assert logger.level == logging.WARNING
    finally:
        logger.setLevel(previous_level)
        if previous_environment_level is None:
            os.environ.pop(runtime_logging.LOG_LEVEL_ENV, None)
        else:
            os.environ[runtime_logging.LOG_LEVEL_ENV] = previous_environment_level
        if previous_gui_level is None:
            os.environ.pop(runtime_logging.GUI_LOG_LEVEL_ENV, None)
        else:
            os.environ[runtime_logging.GUI_LOG_LEVEL_ENV] = previous_gui_level
        if previous_file_level is None:
            os.environ.pop(runtime_logging.FILE_LOG_LEVEL_ENV, None)
        else:
            os.environ[runtime_logging.FILE_LOG_LEVEL_ENV] = previous_file_level


def test_log_directory_uses_local_app_data() -> None:
    path = runtime_logging.log_directory(
        {"LOCALAPPDATA": r"C:\\Users\\Ada\\AppData\\Local"}
    )

    assert (
        path == Path(r"C:\\Users\\Ada\\AppData\\Local") / "CapsWriter-Offline" / "Logs"
    )


def test_log_directory_falls_back_to_app_data() -> None:
    path = runtime_logging.log_directory(
        {"APPDATA": r"C:\\Users\\Ada\\AppData\\Roaming"}
    )

    assert (
        path
        == Path(r"C:\\Users\\Ada\\AppData\\Roaming") / "CapsWriter-Offline" / "Logs"
    )


def test_log_directory_honors_explicit_override() -> None:
    path = runtime_logging.log_directory({"CAPSWRITER_LOG_DIR": r"D:\\portable\\logs"})

    assert path == Path(r"D:\\portable\\logs")


def test_console_messages_keep_recognized_text_but_redact_credentials() -> None:
    assert (
        runtime_logging._sanitize_console_message("识别结果：private dictated text")
        == "识别结果：private dictated text"
    )
    assert (
        runtime_logging._sanitize_console_message("api_key=secret-value")
        == "api_key=[REDACTED]"
    )


def test_configure_runtime_logging_creates_structured_session(
    monkeypatch, tmp_path: Path
) -> None:
    logger = logging.getLogger("capswriter")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    monkeypatch.setenv("CAPSWRITER_LOG_DIR", str(tmp_path / "Logs"))

    session = runtime_logging.configure_runtime_logging("test")
    session.logger.info("test entry")

    assert session.handler in session.logger.handlers
    assert session.session_directory.parent == tmp_path / "Logs"
    assert not session.current_jsonl_path.exists()
    assert session.health["jsonl"].state == "disabled"
    assert session.current_text_path.is_file()
    assert "test entry" in session.current_text_path.read_text(encoding="utf-8")
    assert not (tmp_path / "Logs" / "capswriter.log").exists()

    session.close()
    assert (session.session_directory / "session.closed.json").is_file()
