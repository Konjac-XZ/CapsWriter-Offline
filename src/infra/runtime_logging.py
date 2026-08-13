"""Application-local diagnostic logging.

Runtime files must never be created next to the executable or current working
directory.  On Windows, diagnostic logs belong in the per-user Local AppData
directory because they are machine-local and can grow over time.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import Mapping


APP_DIRECTORY_NAME = "CapsWriter-Offline"
LOG_DIRECTORY_NAME = "Logs"
LOG_FILE_NAME = "capswriter.log"
LOG_LEVEL_ENV = "CAPSWRITER_LOG_LEVEL"
TRACE_LEVEL = 5
LOG_LEVELS = {
    "TRACE": TRACE_LEVEL,
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
MAX_LOG_BYTES = 2 * 1024 * 1024
BACKUP_LOG_COUNT = 5
_exception_hooks_installed = False
_CONSOLE_TRACE_STYLES = frozenset({"dim", "bright_black", "#888888"})
_CONSOLE_TRACE_PREFIXES = (
    "[timing]",
    "[transcript-delta]",
    "录音时长：",
    "总时延：",
)


# Python reserves numeric levels below DEBUG for application-specific detail.
# Register TRACE once so file formatters and test capture show a stable name.
logging.addLevelName(TRACE_LEVEL, "TRACE")


def trace(logger: logging.Logger, message: str, *args: object) -> None:
    """Emit a very high-volume diagnostic event at the TRACE level."""
    logger.log(TRACE_LEVEL, message, *args)


def configured_log_level(environ: Mapping[str, str] | None = None) -> int:
    """Resolve the runtime file-log threshold, defaulting safely to INFO."""
    env = os.environ if environ is None else environ
    configured = env.get(LOG_LEVEL_ENV, "INFO").strip().upper()
    return LOG_LEVELS.get(configured, logging.INFO)


def get_runtime_log_level() -> str:
    """Return the effective CapsWriter file-log threshold by stable name."""
    level = logging.getLogger("capswriter").getEffectiveLevel()
    name = logging.getLevelName(level)
    return name if isinstance(name, str) and name in LOG_LEVELS else str(level)


def set_runtime_log_level(level: str) -> str:
    """Apply and remember a validated log threshold for the current process."""
    normalized = str(level).strip().upper()
    numeric_level = LOG_LEVELS.get(normalized)
    if numeric_level is None:
        supported = ", ".join(LOG_LEVELS)
        raise ValueError(
            f"unsupported log level: {level!r}; expected one of {supported}"
        )
    logging.getLogger("capswriter").setLevel(numeric_level)
    os.environ[LOG_LEVEL_ENV] = normalized
    return normalized


def console_message_log_level(message: object, style: object | None = None) -> int:
    """Classify GUI-visible console output separately from its file-log severity."""
    normalized_style = str(style).strip().casefold() if style is not None else ""
    normalized_message = str(message).lstrip().casefold()
    if normalized_style in _CONSOLE_TRACE_STYLES or normalized_message.startswith(
        _CONSOLE_TRACE_PREFIXES
    ):
        return TRACE_LEVEL
    return logging.INFO


class ResilientRotatingFileHandler(RotatingFileHandler):
    """Keep logging when another Windows process blocks log rotation.

    ``RotatingFileHandler`` closes its own stream before renaming the active
    file, but another CapsWriter process may still have that file open.  Windows
    then rejects the rename with ``WinError 32``.  Reopening the active file
    lets this process keep appending; a later emit retries the rollover after
    the competing handle has gone away.
    """

    def doRollover(self) -> None:  # noqa: N802 - logging API spelling
        try:
            super().doRollover()
        except OSError:
            if self.stream is None and not self.delay:
                self.stream = self._open()


def application_data_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Return the per-user machine-local application directory without creating it."""
    env = os.environ if environ is None else environ
    if local_app_data := env.get("LOCALAPPDATA"):
        base_directory = Path(local_app_data)
    elif app_data := env.get("APPDATA"):
        base_directory = Path(app_data)
    elif sys.platform == "win32":
        base_directory = Path.home() / "AppData" / "Local"
    else:
        base_directory = Path.home() / ".local" / "state"
    return base_directory / APP_DIRECTORY_NAME


def log_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Return the per-user directory for diagnostic logs without creating it.

    ``LOCALAPPDATA`` is the Windows location for non-roaming, potentially large
    runtime data.  ``CAPSWRITER_LOG_DIR`` exists for portable deployments and
    automated tests; it is intentionally an explicit opt-in override.
    """
    env = os.environ if environ is None else environ
    if override := env.get("CAPSWRITER_LOG_DIR"):
        return Path(override).expanduser()

    return application_data_directory(env) / LOG_DIRECTORY_NAME


def log_file_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the active log-file path without creating it."""
    return log_directory(environ) / LOG_FILE_NAME


def _sanitize_console_message(message: str) -> str:
    """Keep local console diagnostics readable while redacting credentials."""
    return re.sub(
        r"(api[_ -]?key\s*[=:]\s*)\S+",
        r"\1[REDACTED]",
        message,
        flags=re.IGNORECASE,
    )


def record_console_message(message: object, *, style: object | None = None) -> None:
    """Persist a console event without allowing logging failures to affect ASR."""
    try:
        logger = logging.getLogger("capswriter.console")
        if logger.handlers or logger.propagate:
            style_suffix = f" style={style}" if style else ""
            logger.log(
                console_message_log_level(message, style),
                "%s%s",
                _sanitize_console_message(str(message)),
                style_suffix,
            )
    except Exception:
        pass


def _log_unhandled_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_traceback: TracebackType | None,
) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        return
    logging.getLogger("capswriter.unhandled").error(
        "Unhandled exception", exc_info=(exc_type, exc_value, exc_traceback)
    )


def configure_runtime_logging(component: str) -> logging.Logger:
    """Configure bounded UTF-8 diagnostic logging for one application process.

    The operation is idempotent.  A failure to create Local AppData logs is
    deliberately non-fatal: speech input remains usable on locked-down hosts.
    """
    global _exception_hooks_installed

    logger = logging.getLogger("capswriter")
    logger.setLevel(configured_log_level())
    logger.propagate = False

    if not any(
        isinstance(handler, ResilientRotatingFileHandler) for handler in logger.handlers
    ):
        try:
            directory = log_directory()
            directory.mkdir(parents=True, exist_ok=True)
            handler = ResilientRotatingFileHandler(
                directory / LOG_FILE_NAME,
                maxBytes=MAX_LOG_BYTES,
                backupCount=BACKUP_LOG_COUNT,
                encoding="utf-8",
                delay=True,
            )
            handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s %(levelname)-8s %(process)d %(name)s: %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            logger.addHandler(handler)
        except OSError:
            return logger

    if not _exception_hooks_installed:
        previous_excepthook = sys.excepthook

        def excepthook(
            exc_type: type[BaseException],
            exc_value: BaseException,
            exc_traceback: TracebackType | None,
        ) -> None:
            _log_unhandled_exception(exc_type, exc_value, exc_traceback)
            previous_excepthook(exc_type, exc_value, exc_traceback)

        sys.excepthook = excepthook

        previous_threading_excepthook = threading.excepthook

        def threading_excepthook(args: threading.ExceptHookArgs) -> None:
            if args.exc_value is not None:
                _log_unhandled_exception(
                    args.exc_type, args.exc_value, args.exc_traceback
                )
            previous_threading_excepthook(args)

        threading.excepthook = threading_excepthook
        _exception_hooks_installed = True

    logger.info("Runtime logging initialized for component=%s", component)
    return logger
