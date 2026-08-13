import hashlib
import json
import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from src.infra.runtime_logging import log_exception


ROOT = Path(__file__).resolve().parents[2]
TMP_DIR = ROOT / ".tmp"
ABANDON_CLAIM_DIR = TMP_DIR / "abandon_claims"
ABANDON_REQUEST_PATH = TMP_DIR / "abandon_current_request.json"
CLEAR_HISTORY_CLAIM_DIR = TMP_DIR / "clear_history_claims"
CLEAR_HISTORY_REQUEST_PATH = TMP_DIR / "clear_finalized_history_request.json"
_LOGGER = logging.getLogger("capswriter.audio.control_requests")


class RequestReadState(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"
    ERROR = "error"


class RequestClaimState(StrEnum):
    CLAIMED = "claimed"
    ALREADY_CLAIMED = "already_claimed"
    INVALID = "invalid"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class RequestReadResult:
    state: RequestReadState
    request: dict[str, Any] | None = None
    event_id: str | None = None


@dataclass(frozen=True, slots=True)
class RequestClaimResult:
    state: RequestClaimState
    event_id: str | None = None


def _read_request(path: Path, *, event: str) -> RequestReadResult:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("request_id") is None:
            raise ValueError("request payload must be an object with request_id")
        return RequestReadResult(RequestReadState.PRESENT, payload)
    except FileNotFoundError:
        return RequestReadResult(RequestReadState.ABSENT)
    except Exception as exc:
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            event,
            "读取控制请求失败",
            exc,
            request_file=path.name,
        )
        return RequestReadResult(RequestReadState.ERROR, event_id=event_id)


def read_abandon_request() -> RequestReadResult:
    return _read_request(
        ABANDON_REQUEST_PATH,
        event="control_request.abandon_read_failed",
    )


def write_abandon_request() -> dict[str, Any]:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"request_id": time.time_ns(), "created_at": time.time()}
    tmp = ABANDON_REQUEST_PATH.with_name(
        f".{ABANDON_REQUEST_PATH.name}.{time.time_ns()}.tmp"
    )
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(ABANDON_REQUEST_PATH)
    return payload


def read_clear_history_request() -> RequestReadResult:
    return _read_request(
        CLEAR_HISTORY_REQUEST_PATH,
        event="control_request.clear_history_read_failed",
    )


def write_clear_history_request() -> dict[str, Any]:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"request_id": time.time_ns(), "created_at": time.time()}
    tmp = CLEAR_HISTORY_REQUEST_PATH.with_name(
        f".{CLEAR_HISTORY_REQUEST_PATH.name}.{time.time_ns()}.tmp"
    )
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CLEAR_HISTORY_REQUEST_PATH)
    return payload


def _abandon_claim_path(request_id: Any) -> Path:
    request_key = str(request_id).encode("utf-8", errors="replace")
    claim_name = hashlib.sha256(request_key).hexdigest()
    return ABANDON_CLAIM_DIR / f"{claim_name}.json"


def _prune_abandon_claims(max_age_s: float = 86400.0) -> None:
    try:
        cutoff = time.time() - max_age_s
        for path in ABANDON_CLAIM_DIR.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass
    except Exception:
        pass


def _claim_request(
    request_id: Any,
    *,
    claim_dir: Path,
    claim_path: Path,
    event: str,
) -> RequestClaimResult:
    if request_id is None:
        return RequestClaimResult(RequestClaimState.INVALID)
    payload = {"request_id": request_id, "claimed_at": time.time()}
    try:
        claim_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            event,
            "领取控制请求失败",
            exc,
            request_id=str(request_id),
            claim_file=claim_path.name,
        )
        return RequestClaimResult(RequestClaimState.ERROR, event_id=event_id)

    try:
        with claim_path.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        return RequestClaimResult(RequestClaimState.CLAIMED)
    except FileExistsError:
        return RequestClaimResult(RequestClaimState.ALREADY_CLAIMED)
    except Exception as exc:
        event_id = log_exception(
            _LOGGER,
            "ERROR",
            event,
            "领取控制请求失败",
            exc,
            request_id=str(request_id),
            claim_file=claim_path.name,
        )
        return RequestClaimResult(RequestClaimState.ERROR, event_id=event_id)


def claim_abandon_request(request_id: Any) -> RequestClaimResult:
    _prune_abandon_claims()
    return _claim_request(
        request_id,
        claim_dir=ABANDON_CLAIM_DIR,
        claim_path=_abandon_claim_path(request_id),
        event="control_request.abandon_claim_failed",
    )


def _clear_history_claim_path(request_id: Any) -> Path:
    request_key = str(request_id).encode("utf-8", errors="replace")
    claim_name = hashlib.sha256(request_key).hexdigest()
    return CLEAR_HISTORY_CLAIM_DIR / f"{claim_name}.json"


def _prune_clear_history_claims(max_age_s: float = 86400.0) -> None:
    try:
        cutoff = time.time() - max_age_s
        for path in CLEAR_HISTORY_CLAIM_DIR.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass
    except Exception:
        pass


def claim_clear_history_request(request_id: Any) -> RequestClaimResult:
    _prune_clear_history_claims()
    return _claim_request(
        request_id,
        claim_dir=CLEAR_HISTORY_CLAIM_DIR,
        claim_path=_clear_history_claim_path(request_id),
        event="control_request.clear_history_claim_failed",
    )
