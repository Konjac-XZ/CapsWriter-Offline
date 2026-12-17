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


@pytest.fixture(autouse=True)
def isolated_dictation(monkeypatch):
    import asyncio

    from src.audio.recording import AudioCapture
    from src.infra.cosmic import Cosmic
    from src.pipeline.dictation import DictationSession

    monkeypatch.setattr(Cosmic, "dictation", DictationSession())
    monkeypatch.setattr(Cosmic, "capture", AudioCapture())
    monkeypatch.setattr(Cosmic, "queue_out", asyncio.Queue(), raising=False)
    monkeypatch.setattr(Cosmic, "loop", None)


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
