from __future__ import annotations

import logging
import os
import shutil
import tempfile
from pathlib import Path


_PYTEST_LOG_DIRECTORY = Path(tempfile.mkdtemp(prefix="capswriter-pytest-logs-"))


# Pytest exercises Qt widget logic but must never create windows on the desktop.
# This is set during conftest loading, before any test module imports PySide6.
os.environ["QT_QPA_PLATFORM"] = "offscreen"

# Runtime modules configure logging during test collection.  Redirect every
# pytest process before those imports so fake provider errors and synthetic TSF
# traffic never enter the user's real Local AppData log.
os.environ["CAPSWRITER_LOG_DIR"] = str(_PYTEST_LOG_DIRECTORY)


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
