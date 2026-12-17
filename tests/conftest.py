from __future__ import annotations

import logging
import os
import shutil
import tempfile
from pathlib import Path

import pytest


_PYTEST_LOG_DIRECTORY = Path(tempfile.mkdtemp(prefix="capswriter-pytest-logs-"))


# Runtime modules configure logging during test collection.  Redirect every
# pytest process before those imports so fake provider errors and synthetic TSF
# traffic never enter the user's real Local AppData log.
os.environ["CAPSWRITER_LOG_DIR"] = str(_PYTEST_LOG_DIRECTORY)


@pytest.fixture
def channels(isolated_dictation):
    return isolated_dictation


@pytest.fixture(autouse=True)
def isolated_dictation(monkeypatch):
    from src.pipeline.channels import DictationChannels
    from src.audio.stream import configure_input_device
    from src.keyboard import shortcut_handler
    from src.infra.cosmic import Cosmic

    channels = DictationChannels()
    configure_input_device(channels.capture)
    shortcut_handler.configure_recording(channels)
    monkeypatch.setattr(shortcut_handler, "_unbind", [])
    # Keep the legacy no-argument consumer isolated for existing integration callers.
    monkeypatch.setattr(Cosmic, "dictation", channels.dictation)
    monkeypatch.setattr(Cosmic, "queue_out", channels.queue_out)
    return channels


def pytest_sessionfinish() -> None:
    """Close test-owned log files and remove them after each pytest session."""
    logger = logging.getLogger("capswriter")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    shutil.rmtree(_PYTEST_LOG_DIRECTORY, ignore_errors=True)
