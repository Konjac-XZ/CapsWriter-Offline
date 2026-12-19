import json
import math
import time
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import ctypes
import wave
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

import numpy as np

from src.transcribe.events import RecordingMode
from src.infra.runtime_logging import (
    application_data_directory,
    log_event,
    log_exception,
)


ROOT = Path(__file__).resolve().parents[2]
TMP_DIR = ROOT / ".tmp"
RETRY_AUDIO_DIR = TMP_DIR / "retry_audio"
RETRY_CLAIM_DIR = TMP_DIR / "retry_claims"
RETRY_REQUEST_PATH = TMP_DIR / "retry_latest_request.json"
RECORDINGS_DIR = application_data_directory() / "Recordings"
RECORDING_MAX_AGE = timedelta(days=7)
RECORDING_MAX_BYTES = 384 * 1024 * 1024
RECORDING_LOW_WATER_BYTES = 336 * 1024 * 1024
RECORDING_RETENTION_MUTEX_NAME = "Local\\CapsWriterOffline.AudioRetention.v1"
_LOGGER = logging.getLogger("capswriter.audio.retry_cache")
_retention_fallback_lock = threading.Lock()
_retention_condition = threading.Condition()
_retention_pending: set[Path] = set()
_retention_worker: threading.Thread | None = None
_audio_levels_lock = threading.Lock()
_audio_levels_cache_key: tuple[str, int, int] | None = None
_audio_levels_cache_value: tuple[float, float] | None = None
_RECORDING_PATTERN = re.compile(
    r"^\d{8}T\d{6}\.\d{6}Z_[A-Za-z0-9_-]+(?:\.trimmed)?\.(mp3|wav)$",
    re.IGNORECASE,
)
_RECORDING_TEMP_PATTERN = re.compile(
    r"^\.\d{8}T\d{6}\.\d{6}Z_[A-Za-z0-9_-]+(?:\.trimmed)?\.(mp3|wav)\.\d+\.tmp$",
    re.IGNORECASE,
)


class RetryRequestReadState(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"
    ERROR = "error"


class RetryClaimState(StrEnum):
    CLAIMED = "claimed"
    ALREADY_CLAIMED = "already_claimed"
    INVALID = "invalid"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class RetryRequestReadResult:
    state: RetryRequestReadState
    request: dict[str, Any] | None = None
    event_id: str | None = None


@dataclass(frozen=True, slots=True)
class RetryClaimResult:
    state: RetryClaimState
    event_id: str | None = None


_MIME_TO_SUFFIX = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
}

_SUFFIX_TO_MIME = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}


def suffix_for_mime(mime: str) -> str:
    return _MIME_TO_SUFFIX.get((mime or "").lower(), ".wav")


def mime_for_path(path: Path) -> str:
    return _SUFFIX_TO_MIME.get(path.suffix.lower(), "audio/wav")


def latest_audio_path_for_mime(mime: str) -> Path:
    """Return the legacy fixed cache path used before recording archives."""
    return RETRY_AUDIO_DIR / f"latest{suffix_for_mime(mime)}"


def _atomic_write(path: Path, data: bytes) -> Path:
    tmp = path.with_name(f".{path.name}.{time.time_ns()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return path


def _is_reparse_or_link(path: Path) -> bool:
    try:
        details = path.lstat()
    except OSError:
        return True
    return _is_reparse_or_link_stat(details)


def _is_reparse_or_link_stat(details: os.stat_result) -> bool:
    attributes = getattr(details, "st_file_attributes", 0)
    return stat.S_ISLNK(details.st_mode) or bool(
        attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


class _RecordingRetentionMutex(AbstractContextManager[bool]):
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
            handle = kernel32.CreateMutexW(None, False, RECORDING_RETENTION_MUTEX_NAME)
            if not handle:
                return False
            self._handle = int(handle)
            result = kernel32.WaitForSingleObject(handle, 0)
            self._acquired = result in (0, 0x80)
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


def _recording_files(root: Path) -> list[Path]:
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    return [
        path
        for path in entries
        if _RECORDING_PATTERN.fullmatch(path.name)
        and not _is_reparse_or_link(path)
        and path.is_file()
    ]


def _recording_groups(root: Path) -> list[tuple[float, list[Path]]]:
    """Treat full and trimmed files as one unit when applying retention."""
    groups: dict[str, list[tuple[float, Path]]] = {}
    for path in _recording_files(root):
        try:
            modified_at = path.stat().st_mtime
        except OSError:
            continue
        key = path.stem.removesuffix(".trimmed")
        groups.setdefault(key, []).append((modified_at, path))
    return sorted(
        (
            (min(modified_at for modified_at, _ in files), [path for _, path in files])
            for files in groups.values()
        ),
        key=lambda group: group[0],
    )


@dataclass(frozen=True, slots=True)
class RetryRecording:
    path: Path
    mode: RecordingMode


def _archive_stem(recorded_at: float, task_id: str) -> str:
    timestamp = datetime.fromtimestamp(recorded_at, UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    safe_task_id = re.sub(r"[^A-Za-z0-9_-]+", "_", task_id).strip("_") or "task"
    return f"{timestamp}_{safe_task_id}"


_unavailable_index: Path | None = None


def reserve_latest_recording(
    task_id: str, recorded_at: float, mode: RecordingMode
) -> None:
    """Pin retry to this task before encoding, even if its archive later fails."""
    global _unavailable_index
    index = RECORDINGS_DIR / "latest.json"
    _unavailable_index = index
    data = {"stem": _archive_stem(recorded_at, task_id), "mode": mode.value}
    try:
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(index, json.dumps(data).encode())
    except OSError as exc:
        # An empty index also blocks legacy fallback after restart on a full disk.
        try:
            if not index.exists() or not _is_reparse_or_link(index):
                index.write_bytes(b"")
        except OSError:
            pass
        log_exception(
            _LOGGER,
            "WARNING",
            "recording.retry_index_failed",
            "无法记录最近录音，已禁用本次重试",
            exc,
            task_id=task_id,
        )
        return
    _unavailable_index = None


def get_latest_recording() -> RetryRecording | None:
    index = RECORDINGS_DIR / "latest.json"
    if _unavailable_index == index:
        return None
    try:
        raw = index.read_bytes()
    except FileNotFoundError:
        path = _legacy_latest_audio_path()
        return RetryRecording(path, RecordingMode.POLISH) if path else None
    except OSError:
        return None
    try:
        data = json.loads(raw)
        stem = data["stem"]
        mode = RecordingMode(data["mode"])
    except (ValueError, KeyError, TypeError):
        return None
    if (
        not isinstance(stem, str)
        or stem.lower().endswith(".trimmed")
        or not _RECORDING_PATTERN.fullmatch(f"{stem}.wav")
    ):
        return None
    for suffix in (".mp3", ".wav"):
        path = RECORDINGS_DIR / f"{stem}{suffix}"
        if _usable_recording(path):
            return RetryRecording(path, mode)
    return None


def _usable_recording(path: Path) -> bool:
    try:
        details = path.lstat()
    except OSError:
        return False
    return (
        details.st_size > 0
        and stat.S_ISREG(details.st_mode)
        and not _is_reparse_or_link_stat(details)
    )


def get_latest_audio_path() -> Path | None:
    latest = get_latest_recording()
    return latest.path if latest else None


def _legacy_latest_audio_path() -> Path | None:
    try:
        names = os.listdir(RECORDINGS_DIR)
    except OSError:
        names = []
    # Archive filenames sort by UTC timestamp. Inspect metadata only until the
    # newest usable full recording is found.
    for name in sorted(names, reverse=True):
        if not _RECORDING_PATTERN.fullmatch(name) or name.rsplit(".", 1)[0].endswith(
            ".trimmed"
        ):
            continue
        path = RECORDINGS_DIR / name
        if _usable_recording(path):
            return path

    # Preserve retry/playback across an upgrade until the first new archive exists.
    for suffix in (".mp3", ".wav"):
        path = RETRY_AUDIO_DIR / f"latest{suffix}"
        if path.exists() and path.is_file() and path.stat().st_size > 0:
            return path
    return None


def trimmed_recording_path(original: Path, mime: str) -> Path:
    return original.with_name(f"{original.stem}.trimmed{suffix_for_mime(mime)}")


def get_latest_playback_path() -> Path | None:
    """Prefer the trimmed sibling of the newest full recording, never an older one."""
    original = get_latest_audio_path()
    if original is None:
        return None
    for mime in ("audio/mpeg", "audio/wav"):
        trimmed = trimmed_recording_path(original, mime)
        try:
            if (
                not _is_reparse_or_link(trimmed)
                and trimmed.is_file()
                and trimmed.stat().st_size > 0
            ):
                return trimmed
        except OSError:
            pass
    return original


def write_optional_trimmed_recording(original: Path, payload: bytes, mime: str) -> Path:
    target = _atomic_write(trimmed_recording_path(original, mime), payload)
    if original.parent == RECORDINGS_DIR:
        _schedule_recording_retention(original.parent)
    return target


def _analyze_wav_levels(path: Path) -> tuple[float, float] | None:
    with wave.open(str(path), "rb") as recording:
        if recording.getcomptype() != "NONE" or recording.getsampwidth() != 2:
            return None
        sample_count = 0
        square_sum = 0.0
        peak = 0.0
        while frames := recording.readframes(65_536):
            samples = np.frombuffer(frames, dtype="<i2").astype(np.float64)
            sample_count += samples.size
            square_sum += float(np.dot(samples, samples))
            peak = max(peak, float(np.max(np.abs(samples))))

    if sample_count == 0 or square_sum <= 0.0 or peak <= 0.0:
        return None
    scale = 32_768.0
    average_dbfs = 20.0 * math.log10(math.sqrt(square_sum / sample_count) / scale)
    peak_dbfs = 20.0 * math.log10(peak / scale)
    return average_dbfs, peak_dbfs


def _analyze_mp3_levels(path: Path) -> tuple[float, float] | None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    flags = (
        subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    )
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-nostdin",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=flags,
        check=False,
    )
    if result.returncode != 0:
        return None
    average = re.search(r"mean_volume:\s*([-+]?\d+(?:\.\d+)?)\s*dB", result.stderr)
    peak = re.search(r"max_volume:\s*([-+]?\d+(?:\.\d+)?)\s*dB", result.stderr)
    if average is None or peak is None:
        return None
    return float(average.group(1)), float(peak.group(1))


def get_latest_audio_levels() -> tuple[float, float] | None:
    """Return RMS and peak dBFS for the latest archived recording."""
    path = get_latest_playback_path()
    if path is None:
        return None
    try:
        details = path.stat()
    except OSError:
        return None
    cache_key = (str(path), details.st_size, details.st_mtime_ns)

    global _audio_levels_cache_key, _audio_levels_cache_value
    with _audio_levels_lock:
        if cache_key == _audio_levels_cache_key:
            return _audio_levels_cache_value
        try:
            levels = (
                _analyze_wav_levels(path)
                if path.suffix.casefold() == ".wav"
                else _analyze_mp3_levels(path)
            )
        except (OSError, subprocess.SubprocessError, wave.Error, ValueError):
            levels = None
        _audio_levels_cache_key = cache_key
        _audio_levels_cache_value = levels
        return levels


def has_retry_audio() -> bool:
    return get_latest_audio_path() is not None


def cleanup_recording_retention(
    root: Path = RECORDINGS_DIR,
    *,
    now: datetime | None = None,
    max_age: timedelta = RECORDING_MAX_AGE,
    max_bytes: int = RECORDING_MAX_BYTES,
    low_water_bytes: int = RECORDING_LOW_WATER_BYTES,
) -> bool:
    """Delete expired/oldest recordings while leaving unknown files untouched."""
    with _RecordingRetentionMutex() as acquired:
        if not acquired:
            return True
        instant = now or datetime.now(UTC)
        groups = _recording_groups(root)
        cutoff = (instant - max_age).timestamp()
        try:
            entries = list(root.iterdir())
        except OSError:
            return True
        for path in entries:
            try:
                if (
                    _RECORDING_TEMP_PATTERN.fullmatch(path.name)
                    and not _is_reparse_or_link(path)
                    and path.is_file()
                    and path.stat().st_mtime < cutoff
                ):
                    path.unlink()
            except OSError:
                pass
        for modified_at, paths in groups:
            if modified_at >= cutoff:
                continue
            for path in paths:
                try:
                    path.unlink()
                except OSError:
                    pass

        try:
            entries = list(root.iterdir())
        except OSError:
            return True
        total = 0
        for path in entries:
            if _is_reparse_or_link(path) or not path.is_file():
                continue
            try:
                total += path.stat().st_size
            except OSError:
                pass
        if total <= max_bytes:
            return True

        for _, paths in _recording_groups(root):
            for path in paths:
                try:
                    size = path.stat().st_size
                    path.unlink()
                    total -= size
                except OSError:
                    pass
            if total <= low_water_bytes:
                return True
        return total <= max_bytes


def _run_recording_retention() -> None:
    while True:
        with _retention_condition:
            _retention_condition.wait_for(lambda: bool(_retention_pending))
            root = _retention_pending.pop()
        try:
            if not cleanup_recording_retention(root):
                log_event(
                    _LOGGER,
                    "WARNING",
                    "recording.retention_unsatisfied",
                    "录音保留预算无法安全满足",
                    recordings_directory=str(root),
                )
        except Exception as exc:
            log_exception(
                _LOGGER,
                "WARNING",
                "recording.retention_failed",
                "录音保留清理失败",
                exc,
                recordings_directory=str(root),
            )


def _schedule_recording_retention(root: Path) -> None:
    """Coalesce directory scans while leaving archive writes independent."""
    global _retention_worker
    try:
        with _retention_condition:
            _retention_pending.add(root)
            if _retention_worker is None or not _retention_worker.is_alive():
                worker = threading.Thread(
                    target=_run_recording_retention,
                    name="capswriter-recording-retention",
                    daemon=True,
                )
                worker.start()
                _retention_worker = worker
            _retention_condition.notify()
    except RuntimeError as exc:
        log_exception(
            _LOGGER,
            "WARNING",
            "recording.retention_worker_failed",
            "无法启动录音保留清理",
            exc,
            recordings_directory=str(root),
        )


def write_recording_archive(
    audio_bytes: bytes,
    mime: str,
    *,
    task_id: str,
    recorded_at: float,
    trimmed: bool = False,
) -> Path:
    """Atomically persist one completed recording and schedule retention."""
    if not audio_bytes:
        raise ValueError("recording archive cannot be empty")
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    stem = _archive_stem(recorded_at, task_id)
    variant = ".trimmed" if trimmed else ""
    target = RECORDINGS_DIR / f"{stem}{variant}{suffix_for_mime(mime)}"
    target = _atomic_write(target, audio_bytes)
    _schedule_recording_retention(target.parent)
    return target


def read_retry_request() -> RetryRequestReadResult:
    try:
        payload = json.loads(RETRY_REQUEST_PATH.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("request_id") is None:
            raise ValueError("retry request must be an object with request_id")
        return RetryRequestReadResult(RetryRequestReadState.PRESENT, payload)
    except FileNotFoundError:
        return RetryRequestReadResult(RetryRequestReadState.ABSENT)
    except Exception as exc:
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            "retry.request_read_failed",
            "读取重试请求失败",
            exc,
            request_file=RETRY_REQUEST_PATH.name,
        )
        return RetryRequestReadResult(RetryRequestReadState.ERROR, event_id=event_id)


def write_retry_request() -> dict[str, Any]:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"request_id": time.time_ns(), "created_at": time.time()}
    tmp = RETRY_REQUEST_PATH.with_name(
        f".{RETRY_REQUEST_PATH.name}.{time.time_ns()}.tmp"
    )
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(RETRY_REQUEST_PATH)
    return payload


def _retry_claim_path(request_id: Any) -> Path:
    request_key = str(request_id).encode("utf-8", errors="replace")
    claim_name = hashlib.sha256(request_key).hexdigest()
    return RETRY_CLAIM_DIR / f"{claim_name}.json"


def _prune_retry_claims(max_age_s: float = 86400.0) -> None:
    try:
        cutoff = time.time() - max_age_s
        for path in RETRY_CLAIM_DIR.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass
    except Exception:
        pass


def claim_retry_request(request_id: Any) -> RetryClaimResult:
    """Atomically claim a retry request so only one client process handles it."""
    if request_id is None:
        return RetryClaimResult(RetryClaimState.INVALID)

    _prune_retry_claims()
    claim_path = _retry_claim_path(request_id)
    payload = {"request_id": request_id, "claimed_at": time.time()}

    try:
        RETRY_CLAIM_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            "retry.request_claim_failed",
            "领取重试请求失败",
            exc,
            request_id=str(request_id),
            claim_file=claim_path.name,
        )
        return RetryClaimResult(RetryClaimState.ERROR, event_id=event_id)

    try:
        with claim_path.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        return RetryClaimResult(RetryClaimState.CLAIMED)
    except FileExistsError:
        return RetryClaimResult(RetryClaimState.ALREADY_CLAIMED)
    except Exception as exc:
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            "retry.request_claim_failed",
            "领取重试请求失败",
            exc,
            request_id=str(request_id),
            claim_file=claim_path.name,
        )
        return RetryClaimResult(RetryClaimState.ERROR, event_id=event_id)
