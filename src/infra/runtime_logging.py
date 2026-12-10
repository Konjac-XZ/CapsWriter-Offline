"""Per-process structured diagnostic logging.

JSONL is the canonical representation of each event.  A matching, single-line
text representation is written from the same in-memory record for convenient
human inspection.  Logging is deliberately best-effort: a broken diagnostic
sink must not stop speech input.
"""

from __future__ import annotations

import atexit
import contextvars
import ctypes
import json
import logging
import math
import os
import re
import shutil
import stat
import sys
import threading
import time
import traceback
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Callable, Mapping, TextIO, cast


APP_DIRECTORY_NAME = "CapsWriter-Offline"
LOG_DIRECTORY_NAME = "Logs"
JSONL_LOGGING_ENABLED = False
LOG_LEVEL_ENV = "CAPSWRITER_LOG_LEVEL"
GUI_LOG_LEVEL_ENV = "CAPSWRITER_GUI_LOG_LEVEL"
FILE_LOG_LEVEL_ENV = "CAPSWRITER_FILE_LOG_LEVEL"
TRACE_LEVEL = 5
LOG_LEVELS = {
    "TRACE": TRACE_LEVEL,
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
MAX_LOG_BYTES = 4 * 1024 * 1024
MAX_EVENT_BYTES = 256 * 1024
RETENTION_MAX_BYTES = 64 * 1024 * 1024
RETENTION_LOW_WATER_BYTES = 56 * 1024 * 1024
RETENTION_MAX_AGE = timedelta(days=7)
RETENTION_INTERVAL_SECONDS = 15 * 60
SINK_RETRY_SECONDS = 30
DROPPED_SUMMARY_SECONDS = 5 * 60
EXCEPTION_CHAIN_LIMIT = 8
RETENTION_MUTEX_NAME = "Local\\CapsWriterOffline.LogRetention.v1"
_SESSION_DIRECTORY_PATTERN = re.compile(
    r"^[A-Za-z0-9_-]+_\d{8}T\d{6}\.\d{3}Z_p\d+_r(?:"
    r"[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)
_SEGMENT_PATTERN = re.compile(r"^events\.s(\d{4})\.(jsonl|log)$")
_exception_hooks_installed = False
_active_session: LoggingSession | None = None
_configuration_lock = threading.RLock()
_fallback_lock = threading.Lock()
_retention_fallback_lock = threading.Lock()
_diagnostic_context: contextvars.ContextVar[dict[str, object]] = contextvars.ContextVar(
    "capswriter_diagnostic_context", default={}
)


logging.addLevelName(TRACE_LEVEL, "TRACE")


def trace(logger: logging.Logger, message: str, *args: object) -> None:
    """Emit a high-volume diagnostic event at the TRACE level."""
    logger.log(TRACE_LEVEL, message, *args)


def configured_log_level(environ: Mapping[str, str] | None = None) -> int:
    """Resolve the legacy shared threshold, defaulting safely to INFO."""
    env = os.environ if environ is None else environ
    configured = env.get(LOG_LEVEL_ENV, "INFO").strip().upper()
    return LOG_LEVELS.get(configured, logging.INFO)


def _configured_output_log_level(
    environment_name: str,
    environ: Mapping[str, str] | None = None,
) -> int:
    env = os.environ if environ is None else environ
    fallback = env.get(LOG_LEVEL_ENV, "INFO")
    configured = env.get(environment_name, fallback).strip().upper()
    return LOG_LEVELS.get(configured, logging.INFO)


def configured_gui_log_level(environ: Mapping[str, str] | None = None) -> int:
    """Resolve the GUI forwarding threshold with legacy-setting fallback."""
    return _configured_output_log_level(GUI_LOG_LEVEL_ENV, environ)


def configured_file_log_level(environ: Mapping[str, str] | None = None) -> int:
    """Resolve the persistent text threshold with legacy-setting fallback."""
    return _configured_output_log_level(FILE_LOG_LEVEL_ENV, environ)


def _stable_level_name(level: int) -> str:
    name = logging.getLevelName(level)
    return name if isinstance(name, str) and name in LOG_LEVELS else str(level)


def _validated_log_level(level: str) -> tuple[str, int]:
    normalized = str(level).strip().upper()
    numeric_level = LOG_LEVELS.get(normalized)
    if numeric_level is None:
        supported = ", ".join(LOG_LEVELS)
        raise ValueError(
            f"unsupported log level: {level!r}; expected one of {supported}"
        )
    return normalized, numeric_level


def get_runtime_gui_log_level() -> str:
    """Return the active GUI forwarding threshold."""
    session = _active_session
    level = (
        session.handler.gui_level
        if session is not None and not session._closed
        else configured_gui_log_level()
    )
    return _stable_level_name(level)


def get_runtime_file_log_level() -> str:
    """Return the active persistent text threshold."""
    session = _active_session
    level = (
        session.handler.file_level
        if session is not None and not session._closed
        else configured_file_log_level()
    )
    return _stable_level_name(level)


def get_runtime_log_level() -> str:
    """Return the legacy shared threshold (the file threshold when split)."""
    return get_runtime_file_log_level()


def _set_output_log_level(environment_name: str, level: str) -> str:
    normalized, numeric_level = _validated_log_level(level)
    with _configuration_lock:
        os.environ[environment_name] = normalized
        session = _active_session
        if session is not None and not session._closed:
            if environment_name == GUI_LOG_LEVEL_ENV:
                session.handler.gui_level = numeric_level
            else:
                session.handler.file_level = numeric_level
            session.logger.setLevel(
                min(session.handler.gui_level, session.handler.file_level)
            )
        else:
            gui_level = (
                numeric_level
                if environment_name == GUI_LOG_LEVEL_ENV
                else configured_gui_log_level()
            )
            file_level = (
                numeric_level
                if environment_name == FILE_LOG_LEVEL_ENV
                else configured_file_log_level()
            )
            logging.getLogger("capswriter").setLevel(min(gui_level, file_level))
    return normalized


def set_runtime_gui_log_level(level: str) -> str:
    """Apply and remember the GUI forwarding threshold."""
    return _set_output_log_level(GUI_LOG_LEVEL_ENV, level)


def set_runtime_file_log_level(level: str) -> str:
    """Apply and remember the persistent text threshold."""
    return _set_output_log_level(FILE_LOG_LEVEL_ENV, level)


def set_runtime_log_level(level: str) -> str:
    """Apply the legacy shared threshold to both output destinations."""
    normalized, _numeric_level = _validated_log_level(level)
    os.environ[LOG_LEVEL_ENV] = normalized
    set_runtime_gui_log_level(normalized)
    set_runtime_file_log_level(normalized)
    return normalized


def application_data_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Return the per-user machine-local application directory."""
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
    """Return the diagnostic root without creating it."""
    env = os.environ if environ is None else environ
    if override := env.get("CAPSWRITER_LOG_DIR"):
        return Path(override).expanduser()
    return application_data_directory(env) / LOG_DIRECTORY_NAME


def _sanitize_console_message(message: str) -> str:
    """Redact common credential assignments without altering dictated text."""
    return re.sub(
        r"(api[_ -]?key\s*[=:]\s*)\S+",
        r"\1[REDACTED]",
        message,
        flags=re.IGNORECASE,
    )


def _safe_value(value: object, *, depth: int = 0) -> object:
    """Convert fields to bounded JSON-safe values without invoking arbitrary repr."""
    if depth >= 12:
        return "<maximum depth reached>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else f"<{value}>"
    if isinstance(value, str):
        return _sanitize_console_message(value)
    if isinstance(value, Mapping):
        return {
            str(key): _safe_value(item, depth=depth + 1) for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_safe_value(item, depth=depth + 1) for item in value]
    if isinstance(value, bytes):
        return f"<bytes length={len(value)}>"
    return f"<unsupported {type(value).__module__}.{type(value).__qualname__}>"


def _exception_type(exc: BaseException) -> str:
    return f"{type(exc).__module__}.{type(exc).__qualname__}"


def _exception_message(exc: BaseException) -> str:
    try:
        message = _sanitize_console_message(str(exc)).strip()
    except Exception:
        return "<message unavailable>"
    return message or "<no message>"


def _exception_node(exc: BaseException) -> dict[str, object]:
    node: dict[str, object] = {
        "type": _exception_type(exc),
        "message": _exception_message(exc),
        "stack": "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__, chain=False)
        ),
    }
    for attribute in ("hresult", "winerror", "errno", "code"):
        value = getattr(exc, attribute, None)
        if isinstance(value, (str, int)):
            node[attribute] = value
    return node


def _serialize_exception(exc: BaseException) -> dict[str, object]:
    result = _exception_node(exc)
    chain: list[dict[str, object]] = []
    seen = {id(exc)}
    current: BaseException = exc
    for _ in range(EXCEPTION_CHAIN_LIMIT):
        cause = current.__cause__
        context = current.__context__
        related: BaseException
        if cause is not None:
            related = cause
            relation = "cause"
        elif context is not None and not current.__suppress_context__:
            related = context
            relation = "context"
        else:
            break
        if id(related) in seen:
            chain.append({"relation": relation, "cycle": True})
            break
        seen.add(id(related))
        node = _exception_node(related)
        node["relation"] = relation
        chain.append(node)
        current = related
    if chain:
        result["chain"] = chain
    return result


def _exception_from_record(record: logging.LogRecord) -> dict[str, object] | None:
    diagnostic_exception = getattr(record, "diagnostic_exception", None)
    if isinstance(diagnostic_exception, BaseException):
        return _serialize_exception(diagnostic_exception)
    if record.exc_info and record.exc_info[1] is not None:
        exc = record.exc_info[1]
        serialized = _serialize_exception(exc)
        if exc.__traceback__ is None and record.exc_info[2] is not None:
            serialized["stack"] = "".join(traceback.format_exception(*record.exc_info))
        return serialized
    return None


def _utc_timestamp(created: float | None = None) -> str:
    instant = datetime.fromtimestamp(created, UTC) if created else datetime.now(UTC)
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _escape_text_line(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\0", "\\0")
    )


def _json_bytes(record: Mapping[str, object]) -> bytes:
    return (
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _bounded_record(record: dict[str, object]) -> tuple[dict[str, object], bytes]:
    encoded = _json_bytes(record)
    if len(encoded) <= MAX_EVENT_BYTES:
        return record, encoded

    original_size = len(encoded)
    bounded = dict(record)
    bounded["truncated"] = True
    bounded["original_utf8_bytes"] = original_size
    bounded["fields"] = {"truncated": True}
    exception = bounded.get("exception")
    if isinstance(exception, dict):
        exception_fields = cast(dict[str, object], exception)
        bounded["exception"] = {
            "type": exception_fields.get("type") or "builtins.Exception",
            "message": str(exception_fields.get("message") or "<no message>")[:4096],
            "stack": str(exception_fields.get("stack") or "")[:32768],
            "truncated": True,
        }
    message = str(bounded.get("message", ""))
    bounded["message"] = message[:65536]
    encoded = _json_bytes(bounded)
    while len(encoded) > MAX_EVENT_BYTES and bounded["message"]:
        bounded["message"] = str(bounded["message"])[
            : len(str(bounded["message"])) // 2
        ]
        encoded = _json_bytes(bounded)
    if len(encoded) > MAX_EVENT_BYTES:
        bounded["exception"] = None
        bounded["message"] = "<event truncated>"
        encoded = _json_bytes(bounded)
    return bounded, encoded


def _text_bytes(record: Mapping[str, object]) -> bytes:
    fields = json.dumps(
        record.get("fields", {}), ensure_ascii=False, separators=(",", ":")
    )
    exception = record.get("exception")
    exception_text = ""
    if isinstance(exception, Mapping):
        exception_fields = cast(Mapping[str, object], exception)
        exception_text = (
            f" exception={exception_fields.get('type') or 'Exception'}:"
            f"{exception_fields.get('message') or '<no message>'}"
            f" stack={exception_fields.get('stack') or ''}"
        )
    line = (
        f"{record['timestamp_utc']} {str(record['level']):<8} "
        f"run={record['run_id']} seq={record['sequence']} "
        f"event_id={record['event_id']} component={record['component']} "
        f"pid={record['process_id']} tid={record['thread_id']} "
        f"{record['logger']} event={record['event']}: {record['message']} "
        f"fields={fields}{exception_text}"
    )
    encoded = (_escape_text_line(line) + "\n").encode("utf-8")
    if len(encoded) <= MAX_EVENT_BYTES:
        return encoded
    suffix = b" ... <text view truncated>\n"
    prefix = encoded[: MAX_EVENT_BYTES - len(suffix)].decode("utf-8", errors="ignore")
    return prefix.encode("utf-8") + suffix


def _fallback(message: str) -> None:
    """Write directly to the original stderr without re-entering logging."""
    try:
        safe = _escape_text_line(_sanitize_console_message(message))
        encoded = safe.encode("utf-8")[:8192]
        line = encoded.decode("utf-8", errors="ignore") + "\n"
        stderr = sys.__stderr__
        if stderr is None:
            return
        with _fallback_lock:
            stderr.write(line)
            stderr.flush()
    except Exception:
        pass


def _open_append_text(path: Path) -> TextIO:
    """Open an append stream without granting delete sharing on Windows."""
    if os.name != "nt":
        return path.open("a", encoding="utf-8", newline="\n")

    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.CreateFileW(
        str(path),
        0x00000004,  # FILE_APPEND_DATA
        0x00000001 | 0x00000002,  # FILE_SHARE_READ | FILE_SHARE_WRITE
        None,
        4,  # OPEN_ALWAYS
        0x00000080,  # FILE_ATTRIBUTE_NORMAL
        None,
    )
    if handle in (None, 0, ctypes.c_void_p(-1).value):
        error = ctypes.get_last_error()
        raise OSError(error, os.strerror(error), path)
    try:
        descriptor = msvcrt.open_osfhandle(int(handle), os.O_APPEND | os.O_WRONLY)
    except Exception:
        kernel32.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, "a", encoding="utf-8", newline="\n")


@dataclass(slots=True)
class SinkHealth:
    state: str = "healthy"
    dropped: int = 0
    retry_after: float = 0.0
    last_summary: float = 0.0


class _RetentionMutex(AbstractContextManager[bool]):
    """Zero-wait process mutex on Windows, process-local fallback elsewhere."""

    def __init__(self) -> None:
        self._handle: int | None = None
        self._acquired = False

    def __enter__(self) -> bool:
        if os.name != "nt":
            self._acquired = _retention_fallback_lock.acquire(blocking=False)
            return self._acquired
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CreateMutexW.argtypes = (
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_wchar_p,
            )
            kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            handle = kernel32.CreateMutexW(None, False, RETENTION_MUTEX_NAME)
            if not handle:
                return False
            self._handle = int(handle)
            result = kernel32.WaitForSingleObject(handle, 0)
            self._acquired = result in (0, 0x80)  # WAIT_OBJECT_0 / WAIT_ABANDONED
            return self._acquired
        except Exception:
            return False

    def __exit__(self, *args: object) -> None:
        if os.name != "nt":
            if self._acquired:
                _retention_fallback_lock.release()
            return
        if self._handle is None:
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ReleaseMutex.argtypes = (ctypes.c_void_p,)
            kernel32.ReleaseMutex.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
            kernel32.CloseHandle.restype = ctypes.c_int
            if self._acquired:
                kernel32.ReleaseMutex(self._handle)
            kernel32.CloseHandle(self._handle)
        except Exception:
            pass


def _is_reparse_or_link(path: Path) -> bool:
    try:
        details = path.lstat()
    except OSError:
        return True
    attributes = getattr(details, "st_file_attributes", 0)
    return stat.S_ISLNK(details.st_mode) or bool(
        attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _session_is_inactive(session: Path) -> bool:
    """Return whether Windows confirms that no process holds the session lease."""
    lock_path = session / "session.lock"
    if os.name != "nt" or _is_reparse_or_link(lock_path) or not lock_path.is_file():
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CreateFileW.argtypes = (
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        )
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.CreateFileW(
            str(lock_path),
            0x00010000,  # DELETE: incompatible with every live session lease.
            0x00000001 | 0x00000002 | 0x00000004,  # SHARE_READ/WRITE/DELETE
            None,
            3,  # OPEN_EXISTING
            0x00000080,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle in (None, 0, ctypes.c_void_p(-1).value):
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


def _safe_session_directories(root: Path) -> list[Path]:
    try:
        root_resolved = root.resolve(strict=True)
        entries = list(root.iterdir())
    except OSError:
        return []
    sessions: list[Path] = []
    for entry in entries:
        if not _SESSION_DIRECTORY_PATTERN.fullmatch(entry.name):
            continue
        if _is_reparse_or_link(entry) or not entry.is_dir():
            continue
        try:
            entry.resolve(strict=True).relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        sessions.append(entry)
    return sessions


def _session_files(session: Path) -> list[Path]:
    files: list[Path] = []
    try:
        entries = list(session.iterdir())
    except OSError:
        return files
    for entry in entries:
        if _is_reparse_or_link(entry) or not entry.is_file():
            continue
        if _SEGMENT_PATTERN.fullmatch(entry.name) or entry.name in {
            "session.lock",
            "session.closed.json",
        }:
            files.append(entry)
    return files


def _directory_size(session: Path) -> int:
    total = 0
    for path in _session_files(session):
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return total


def _remove_reclaimable_session(session: Path) -> int:
    marker = session / "session.closed.json"
    if not marker.is_file() and not _session_is_inactive(session):
        return 0
    try:
        entries = list(session.iterdir())
    except OSError:
        return 0
    allowed = {"session.lock", "session.closed.json"}
    if any(
        _is_reparse_or_link(entry)
        or (
            entry.name not in allowed and _SEGMENT_PATTERN.fullmatch(entry.name) is None
        )
        for entry in entries
    ):
        return 0
    size = _directory_size(session)
    try:
        shutil.rmtree(session)
    except OSError:
        return 0
    return size


def cleanup_log_retention(
    root: Path,
    *,
    now: datetime | None = None,
    max_age: timedelta = RETENTION_MAX_AGE,
    max_bytes: int = RETENTION_MAX_BYTES,
    low_water_bytes: int = RETENTION_LOW_WATER_BYTES,
) -> bool:
    """Apply bounded, symlink-safe retention without blocking another process.

    Returns ``True`` when the budget is satisfied.  Unknown files are counted
    toward the root budget but are never deleted.
    """
    with _RetentionMutex() as acquired:
        if not acquired:
            return True
        instant = now or datetime.now(UTC)
        sessions = _safe_session_directories(root)
        reclaimable: list[tuple[float, Path]] = []
        for session in sessions:
            marker = session / "session.closed.json"
            if not marker.is_file() and not _session_is_inactive(session):
                continue
            try:
                if marker.is_file():
                    modified = marker.stat().st_mtime
                else:
                    modified = max(
                        (path.stat().st_mtime for path in _session_files(session)),
                        default=session.stat().st_mtime,
                    )
            except OSError:
                continue
            reclaimable.append((modified, session))

        cutoff = (instant - max_age).timestamp()
        for modified, session in sorted(reclaimable):
            if modified < cutoff:
                _remove_reclaimable_session(session)

        def root_size() -> int:
            total = 0
            try:
                entries = list(root.rglob("*"))
            except OSError:
                return 0
            for entry in entries:
                if _is_reparse_or_link(entry):
                    continue
                if entry.is_file():
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        pass
            return total

        total = root_size()
        if total <= max_bytes:
            return True
        for _modified, session in sorted(reclaimable):
            if not session.exists():
                continue
            total -= _remove_reclaimable_session(session)
            if total <= low_water_bytes:
                return True

        # Active sessions may relinquish completed segments, but never their newest one.
        for session in _safe_session_directories(root):
            if (session / "session.closed.json").exists():
                continue
            indices = sorted(
                {
                    int(match.group(1))
                    for path in _session_files(session)
                    if (match := _SEGMENT_PATTERN.fullmatch(path.name))
                }
            )
            for index in indices[:-1]:
                for suffix in ("jsonl", "log"):
                    path = session / f"events.s{index:04d}.{suffix}"
                    try:
                        size = path.stat().st_size
                        path.unlink()
                        total -= size
                    except OSError:
                        pass
                if total <= low_water_bytes:
                    return True
        return total <= max_bytes


@dataclass(slots=True)
class LoggingSession:
    component: str
    root_directory: Path
    session_directory: Path
    run_id: str
    logger: logging.Logger
    handler: StructuredSessionHandler
    started_at: str
    _lock_file: TextIO | None = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)

    @property
    def current_text_path(self) -> Path:
        return self.handler.text_path

    @property
    def current_jsonl_path(self) -> Path:
        return self.handler.jsonl_path

    @property
    def health(self) -> dict[str, SinkHealth]:
        return self.handler.health

    def set_record_listener(
        self,
        listener: Callable[[Mapping[str, object]], None] | None,
    ) -> None:
        """Observe canonical records after persistent text output was attempted."""
        self.handler.set_record_listener(listener)

    def close(self) -> None:
        """Flush, close, and mark a graceful session exactly once."""
        if self._closed:
            return
        self._closed = True
        try:
            self.logger.removeHandler(self.handler)
            self.handler.close()
            marker = {
                "schema_version": 1,
                "run_id": self.run_id,
                "component": self.component,
                "started_at": self.started_at,
                "closed_at": _utc_timestamp(),
                "last_sequence": self.handler.sequence,
            }
            (self.session_directory / "session.closed.json").write_text(
                json.dumps(marker, ensure_ascii=False, separators=(",", ":")) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except OSError as exc:
            _fallback(f"runtime logging close failed: {_exception_message(exc)}")
        finally:
            if self._lock_file is not None:
                try:
                    self._lock_file.close()
                except OSError:
                    pass
                self._lock_file = None

    def __enter__(self) -> LoggingSession:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class StructuredSessionHandler(logging.Handler):
    """Serialize each LogRecord once, then independently write both views."""

    def __init__(
        self,
        *,
        component: str,
        run_id: str,
        root_directory: Path,
        session_directory: Path,
        gui_level: int,
        file_level: int,
    ) -> None:
        super().__init__()
        self.component = component
        self.run_id = run_id
        self.root_directory = root_directory
        self.session_directory = session_directory
        self.gui_level = gui_level
        self.file_level = file_level
        self.sequence = 0
        self.segment = 0
        self._jsonl_stream: TextIO | None = None
        self._text_stream: TextIO | None = None
        self._jsonl_size = 0
        self._text_size = 0
        self._write_lock = threading.RLock()
        self._accepting = True
        self._last_retention = time.monotonic()
        self._retention_requested = threading.Event()
        self.health = {
            "jsonl": SinkHealth(state="disabled"),
            "text": SinkHealth(),
            "retention": SinkHealth(),
        }
        self._record_listener: Callable[[Mapping[str, object]], None] | None = None
        threading.Thread(
            target=self._run_retention,
            name=f"capswriter-{component}-log-retention",
            daemon=True,
        ).start()

    def set_record_listener(
        self,
        listener: Callable[[Mapping[str, object]], None] | None,
    ) -> None:
        with self._write_lock:
            self._record_listener = listener

    @property
    def jsonl_path(self) -> Path:
        return self.session_directory / f"events.s{self.segment:04d}.jsonl"

    @property
    def text_path(self) -> Path:
        return self.session_directory / f"events.s{self.segment:04d}.log"

    def _open_channel(self, channel: str) -> TextIO:
        self.session_directory.mkdir(parents=True, exist_ok=True)
        path = self.jsonl_path if channel == "jsonl" else self.text_path
        stream = _open_append_text(path)
        size = path.stat().st_size
        if channel == "jsonl":
            self._jsonl_stream = stream
            self._jsonl_size = size
        else:
            self._text_stream = stream
            self._text_size = size
        return stream

    def _close_streams(self) -> None:
        for name in ("_jsonl_stream", "_text_stream"):
            stream = getattr(self, name)
            if stream is not None:
                try:
                    stream.flush()
                    stream.close()
                except OSError:
                    pass
                setattr(self, name, None)

    def _rollover_if_needed(self, jsonl_size: int, text_size: int) -> bool:
        if self._jsonl_size == 0 and self._text_size == 0:
            return False
        if (
            self._jsonl_size + jsonl_size <= MAX_LOG_BYTES
            and self._text_size + text_size <= MAX_LOG_BYTES
        ):
            return False
        self._close_streams()
        self.segment += 1
        self._jsonl_size = 0
        self._text_size = 0
        return True

    def _mark_failed(self, channel: str, exc: BaseException, now: float) -> None:
        health = self.health[channel]
        first_failure = health.state == "healthy"
        health.state = "degraded"
        health.dropped += 1
        health.retry_after = now + SINK_RETRY_SECONDS
        if first_failure or now - health.last_summary >= DROPPED_SUMMARY_SECONDS:
            _fallback(
                f"logging sink degraded channel={channel} dropped={health.dropped} "
                f"error={_exception_type(exc)}:{_exception_message(exc)}"
            )
            health.last_summary = now

    def _write_channel(self, channel: str, payload: bytes, now: float) -> None:
        health = self.health[channel]
        if health.state == "degraded" and now < health.retry_after:
            health.dropped += 1
            if now - health.last_summary >= DROPPED_SUMMARY_SECONDS:
                _fallback(
                    f"logging sink still degraded channel={channel} dropped={health.dropped}"
                )
                health.last_summary = now
            return
        stream_name = "_jsonl_stream" if channel == "jsonl" else "_text_stream"
        stream = getattr(self, stream_name)
        try:
            if stream is None:
                stream = self._open_channel(channel)
            stream.write(payload.decode("utf-8"))
            stream.flush()
            if channel == "jsonl":
                self._jsonl_size += len(payload)
            else:
                self._text_size += len(payload)
            if health.state == "degraded":
                dropped = health.dropped
                health.state = "healthy"
                health.dropped = 0
                health.retry_after = 0.0
                _fallback(f"logging sink recovered channel={channel} dropped={dropped}")
        except (OSError, UnicodeError) as exc:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            setattr(self, stream_name, None)
            self._mark_failed(channel, exc, now)

    def request_retention(self, *, force: bool = False) -> None:
        with self._write_lock:
            if not self._accepting:
                return
            now = time.monotonic()
            if not force and now - self._last_retention < RETENTION_INTERVAL_SECONDS:
                return
            self._last_retention = now
            self._retention_requested.set()

    def _run_retention(self) -> None:
        while True:
            self._retention_requested.wait()
            with self._write_lock:
                if not self._accepting:
                    return
                self._retention_requested.clear()
            self._clean_retention()

    def _clean_retention(self) -> None:
        try:
            satisfied = cleanup_log_retention(self.root_directory)
            if not satisfied:
                raise OSError("retention budget cannot be enforced safely")
        except Exception as exc:
            self._mark_failed("retention", exc, time.monotonic())
        else:
            health = self.health["retention"]
            if health.state == "degraded":
                health.state = "healthy"
                health.dropped = 0
                health.retry_after = 0.0
                _fallback("logging retention recovered")

    def _make_record(self, log_record: logging.LogRecord) -> dict[str, object]:
        self.sequence += 1
        context = _diagnostic_context.get()
        explicit_fields = getattr(log_record, "diagnostic_fields", {})
        fields: dict[str, object] = {
            str(key): _safe_value(value) for key, value in context.items()
        }
        if isinstance(explicit_fields, Mapping):
            fields.update(
                {str(key): _safe_value(value) for key, value in explicit_fields.items()}
            )
        event_id = getattr(log_record, "diagnostic_event_id", None) or str(uuid.uuid4())
        event = getattr(log_record, "diagnostic_event", None) or "log.message"
        return {
            "schema_version": 1,
            "timestamp_utc": _utc_timestamp(log_record.created),
            "run_id": self.run_id,
            "sequence": self.sequence,
            "event_id": str(event_id),
            "level": log_record.levelname,
            "component": self.component,
            "process_id": log_record.process,
            "process_name": log_record.processName,
            "thread_id": log_record.thread,
            "thread_name": log_record.threadName,
            "logger": log_record.name,
            "event": str(event),
            "message": _sanitize_console_message(log_record.getMessage()),
            "fields": fields,
            "exception": _exception_from_record(log_record),
        }

    def emit(self, record: logging.LogRecord) -> None:
        canonical: dict[str, object] | None = None
        listener: Callable[[Mapping[str, object]], None] | None = None
        try:
            with self._write_lock:
                if not self._accepting:
                    return
                listener = self._record_listener
                write_to_file = record.levelno >= self.file_level
                forward_to_gui = (
                    listener is not None
                    and record.levelno >= self.gui_level
                    and getattr(record, "diagnostic_forward_to_gui", True)
                )
                if not write_to_file and not forward_to_gui:
                    return
                canonical, jsonl_payload = _bounded_record(self._make_record(record))
                if write_to_file:
                    text_payload = _text_bytes(canonical)
                    jsonl_size = len(jsonl_payload) if JSONL_LOGGING_ENABLED else 0
                    rolled_over = self._rollover_if_needed(
                        jsonl_size, len(text_payload)
                    )
                    now = time.monotonic()
                    if JSONL_LOGGING_ENABLED:
                        self._write_channel("jsonl", jsonl_payload, now)
                    self._write_channel("text", text_payload, now)
                    self.request_retention(force=rolled_over)
                if not forward_to_gui:
                    listener = None
        except Exception as exc:
            _fallback(
                f"runtime logging emit failed error={_exception_type(exc)}:"
                f"{_exception_message(exc)}"
            )
            return

        if canonical is not None and listener is not None:
            try:
                listener(canonical)
            except Exception as exc:
                _fallback(
                    "runtime logging listener failed error="
                    f"{_exception_type(exc)}:{_exception_message(exc)}"
                )

    def close(self) -> None:
        with self._write_lock:
            self._accepting = False
            self._retention_requested.set()
            self._close_streams()
        super().close()


class _DiagnosticContextBinding(AbstractContextManager[None]):
    def __init__(self, fields: Mapping[str, object]) -> None:
        self._fields = fields
        self._token: contextvars.Token[dict[str, object]] | None = None
        self._closed = False

    def close(self) -> None:
        if not self._closed and self._token is not None:
            _diagnostic_context.reset(self._token)
            self._closed = True

    def __enter__(self) -> None:
        merged = dict(_diagnostic_context.get())
        merged.update(self._fields)
        self._token = _diagnostic_context.set(merged)
        return None

    def __exit__(self, *args: object) -> None:
        self.close()


def bind_diagnostic_context(**fields: object) -> AbstractContextManager[None]:
    """Bind structured fields to records emitted in the current async context."""
    return _DiagnosticContextBinding(fields)


def _coerce_level(level: int | str) -> int:
    if isinstance(level, int):
        return level
    normalized = level.strip().upper()
    if normalized not in LOG_LEVELS:
        raise ValueError(f"unsupported log level: {level!r}")
    return LOG_LEVELS[normalized]


def log_event(
    logger: logging.Logger,
    level: int | str,
    event: str,
    message: str,
    *,
    forward_to_gui: bool = True,
    **fields: object,
) -> str:
    """Emit one structured event and return its correlation event ID."""
    event_id = str(uuid.uuid4())
    logger.log(
        _coerce_level(level),
        message,
        extra={
            "diagnostic_event": event,
            "diagnostic_event_id": event_id,
            "diagnostic_fields": fields,
            "diagnostic_forward_to_gui": forward_to_gui,
        },
    )
    return event_id


def log_exception(
    logger: logging.Logger,
    level: int | str,
    event: str,
    message: str,
    exc: BaseException,
    **fields: object,
) -> str:
    """Emit a structured exception without relying on its possibly-empty string."""
    event_id = str(uuid.uuid4())
    logger.log(
        _coerce_level(level),
        message,
        extra={
            "diagnostic_event": event,
            "diagnostic_event_id": event_id,
            "diagnostic_fields": fields,
            "diagnostic_exception": exc,
        },
    )
    return event_id


def _log_unhandled_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_traceback: TracebackType | None,
) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        return
    logger = logging.getLogger("capswriter.unhandled")
    logger.error(
        "发生未处理异常",
        exc_info=(exc_type, exc_value, exc_traceback),
        extra={"diagnostic_event": "runtime.unhandled_exception"},
    )


def _install_exception_hooks() -> None:
    global _exception_hooks_installed
    if _exception_hooks_installed:
        return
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
            _log_unhandled_exception(args.exc_type, args.exc_value, args.exc_traceback)
        previous_threading_excepthook(args)

    threading.excepthook = threading_excepthook
    _exception_hooks_installed = True


def _component_name(component: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", component.strip())
    return safe or "runtime"


def configure_runtime_logging(component: str) -> LoggingSession:
    """Configure and return one independent diagnostic session for this process."""
    global _active_session
    with _configuration_lock:
        logger = logging.getLogger("capswriter")
        gui_level = configured_gui_log_level()
        file_level = configured_file_log_level()
        logger.setLevel(min(gui_level, file_level))
        logger.propagate = False
        _install_exception_hooks()

        root = log_directory().resolve()
        if (
            _active_session is not None
            and not _active_session._closed
            and _active_session.component == component
            and _active_session.root_directory == root
        ):
            return _active_session
        if _active_session is not None:
            _active_session.close()

        run_id = uuid.uuid4().hex
        started_at = _utc_timestamp()
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%f")[:19] + "Z"
        session_name = (
            f"{_component_name(component)}_{timestamp}_p{os.getpid()}_r{run_id}"
        )
        session_directory = root / session_name
        try:
            session_directory.mkdir(parents=True, exist_ok=False)
            lock_file = _open_append_text(session_directory / "session.lock")
        except OSError as exc:
            # Preserve hooks and a usable session object even when files are disabled.
            _fallback(
                f"runtime logging initialization failed error={_exception_type(exc)}:"
                f"{_exception_message(exc)}"
            )
            session_directory = root / session_name
            lock_file = None

        handler = StructuredSessionHandler(
            component=component,
            run_id=run_id,
            root_directory=root,
            session_directory=session_directory,
            gui_level=gui_level,
            file_level=file_level,
        )
        if lock_file is None:
            for health in handler.health.values():
                health.state = "degraded"
                health.retry_after = time.monotonic() + SINK_RETRY_SECONDS
        logger.addHandler(handler)
        session = LoggingSession(
            component=component,
            root_directory=root,
            session_directory=session_directory,
            run_id=run_id,
            logger=logger,
            handler=handler,
            started_at=started_at,
            _lock_file=lock_file,
        )
        _active_session = session
        atexit.register(session.close)
        log_event(
            logger,
            logging.INFO,
            "logging.session_started",
            "运行时日志会话已初始化",
            component=component,
            session_directory=str(session_directory),
        )
        handler.request_retention(force=True)
        return session
