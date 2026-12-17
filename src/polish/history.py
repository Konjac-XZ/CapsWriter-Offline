"""Committed text history shared by dictation, TSF edits and context capture."""

from __future__ import annotations

import logging
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import replace

from src.infra.finalized_history import (
    FinalizedHistoryItem,
    load_finalized_history,
    save_finalized_history,
)
from src.infra.runtime_logging import log_event, log_exception
from src.polish.config_cache import get_polish_config as _cfg
from src.provider.domain import ResolvedModel
from src.transcribe.context_capture import AsrContextCapturePolicy

_LOGGER = logging.getLogger("capswriter.polish.history")
_finalized_history: list[FinalizedHistoryItem] = []
_history_loaded = False
_history_lock = threading.Lock()
_persistence_lock = threading.Lock()


def asr_context_policy(
    model: ResolvedModel | None = None,
) -> AsrContextCapturePolicy | None:
    try:
        from src.provider.provider_config import provider_manager
        from src.transcribe.providers import context_capture_policy_for_model

        resolved = model or provider_manager.get_active_model()
        return context_capture_policy_for_model(resolved) if resolved else None
    except Exception:
        return None


def _asr_history_settings() -> tuple[bool, int]:
    policy = asr_context_policy()
    return (
        (policy.history_enabled, policy.history_max_messages) if policy else (False, 0)
    )


def _ensure_history_loaded_locked() -> None:
    """Populate the in-memory cache once while ``_history_lock`` is held."""
    global _finalized_history, _history_loaded
    if _history_loaded:
        return
    _finalized_history = load_finalized_history()
    _history_loaded = True


def _personalization_enabled() -> bool:
    personalization = _cfg().get("personalization", {})
    if not isinstance(personalization, Mapping):
        return False
    return bool(personalization.get("enabled", False))


def _is_punctuation_only_edit(original: str, current: str) -> bool:
    """Return whether only Unicode punctuation or whitespace changed."""

    if original == current:
        return False

    def without_marks(text: str) -> str:
        return "".join(
            character
            for character in text
            if not character.isspace()
            and not unicodedata.category(character).startswith("P")
        )

    return without_marks(original) == without_marks(current)


def record_finalized_text(
    text: str,
    session_id: str | None = None,
    *,
    get_tracked_text: Callable[[str], str | None] | None = None,
    asr_text: str | None = None,
    polish_textbox_context: str | None = None,
    polish_history_context: list[str] | tuple[str, ...] | None = None,
    defer_save: bool = False,
) -> Callable[[], None] | None:
    """Append *text* to the rolling history buffer (called from recv_result).

    The text should already be post-LLM-polish + regex + pangu + end-punctuation
    so that the history the model sees matches what the user actually typed out.
    """
    global _finalized_history
    if not text or not text.strip():
        return
    h_cfg = _cfg().get("history", {})
    polish_history_enabled = bool(h_cfg.get("enabled", False))
    asr_history_enabled, asr_max_size = _asr_history_settings()
    personalization_enabled = _personalization_enabled() and bool(session_id)
    if (
        not polish_history_enabled
        and not asr_history_enabled
        and not personalization_enabled
    ):
        return
    polish_max_size = (
        max(1, int(h_cfg.get("max_size", 5))) if polish_history_enabled else 0
    )
    max_size = max(
        polish_max_size,
        asr_max_size,
        20 if personalization_enabled else 1,
    )
    with _history_lock:
        _ensure_history_loaded_locked()
        current_text = text.strip()
        # Read the live session under the same lock as edit notifications so
        # a change between COMMIT and history insertion is included exactly once.
        if session_id and get_tracked_text is not None:
            try:
                tracked = get_tracked_text(session_id)
                if tracked is not None and tracked.strip():
                    current_text = tracked.strip()
            except Exception:
                pass
        _finalized_history.append(
            FinalizedHistoryItem(
                original_text=text.strip(),
                current_text=current_text,
                asr_text=(asr_text or text).strip(),
                polish_textbox_context=polish_textbox_context,
                polish_history_context=tuple(polish_history_context or ()),
                session_id=session_id,
                tracking_status=(
                    "unchanged"
                    if current_text == text.strip()
                    or _is_punctuation_only_edit(text.strip(), current_text)
                    else "edited"
                ),
                committed_at=time.time(),
            )
        )
        if len(_finalized_history) > max_size:
            _finalized_history = _finalized_history[-max_size:]
        item = _finalized_history[-1]

    def persist() -> None:
        # Serialize with edits and clear. Snapshot at write time so a queued
        # append cannot resurrect old content. Readers never wait for this I/O.
        with _persistence_lock:
            with _history_lock:
                if not any(entry is item for entry in _finalized_history):
                    return
                snapshot = [replace(entry) for entry in _finalized_history]
            if not save_finalized_history(snapshot):
                log_event(
                    _LOGGER,
                    "WARNING",
                    "history.append_failed",
                    "最终文本已提交，但历史记录未能持久化",
                    session_id=session_id,
                )
            if (
                personalization_enabled
                and session_id
                and item.modified_at is None
                and item.tracking_status == "edited"
            ):
                _journal_correction(session_id, item, current_text)

    if defer_save:
        return persist
    persist()
    return None


def _journal_correction(
    session_id: str, item: FinalizedHistoryItem, corrected_text: str
) -> None:
    try:
        from src.personalization import record_correction

        stored = record_correction(
            session_id=session_id,
            asr_text=item.asr_text,
            polish_textbox_context=item.polish_textbox_context,
            polish_history_context=item.polish_history_context,
            committed_text=item.original_text,
            corrected_text=corrected_text,
            observed_at=item.modified_at,
        )
        if not stored:
            log_event(
                _LOGGER,
                "WARNING",
                "personalization.correction_store_failed",
                "个性化纠错记录未能持久化",
                session_id=session_id,
            )
    except Exception as exc:
        log_exception(
            _LOGGER,
            "WARNING",
            "personalization.correction_store_failed",
            "个性化纠错记录未能持久化",
            exc,
            session_id=session_id,
        )


def get_finalized_history() -> list[str]:
    """Return a snapshot of the history list (oldest to newest).

    Returns an empty list when the history feature is disabled.
    """
    h_cfg = _cfg().get("history", {})
    if not h_cfg.get("enabled", False):
        return []
    max_size: int = max(1, int(h_cfg.get("max_size", 5)))
    with _history_lock:
        _ensure_history_loaded_locked()
        formatted = [
            _format_history_item(item) for item in _finalized_history[-max_size:]
        ]
        return [text for text in formatted if text]


def get_asr_finalized_history(model: ResolvedModel | None = None) -> list[str]:
    if model is None:
        enabled, max_size = _asr_history_settings()
    else:
        policy = asr_context_policy(model)
        enabled = policy.history_enabled if policy else False
        max_size = policy.history_max_messages if policy else 0
    if not enabled or max_size <= 0:
        return []
    with _history_lock:
        _ensure_history_loaded_locked()
        return [
            item.current_text
            for item in _finalized_history[-max_size:]
            if item.current_text
        ]


def _format_history_item(item: FinalizedHistoryItem) -> str:
    if item.tracking_status == "deleted":
        return ""
    if item.tracking_status == "edited" and item.current_text != item.original_text:
        return f"语音上屏：{item.original_text}\n用户改为：{item.current_text}"
    return item.current_text


def update_finalized_text(session_id: str, current_text: str) -> bool:
    """Apply a trusted TSF edit notification to a persisted history item."""
    if not session_id:
        return False
    with _persistence_lock, _history_lock:
        _ensure_history_loaded_locked()
        for item in reversed(_finalized_history):
            if item.session_id != session_id:
                continue
            normalized = current_text.strip()
            if not normalized:
                return False
            was_edited = item.tracking_status == "edited"
            punctuation_only = _is_punctuation_only_edit(item.original_text, normalized)
            previous_current_text = item.current_text
            previous_tracking_status = item.tracking_status
            previous_modified_at = item.modified_at
            item.current_text = normalized
            item.tracking_status = (
                "unchanged"
                if normalized == item.original_text or punctuation_only
                else "edited"
            )
            item.modified_at = time.time()
            if not save_finalized_history(_finalized_history):
                item.current_text = previous_current_text
                item.tracking_status = previous_tracking_status
                item.modified_at = previous_modified_at
                log_event(
                    _LOGGER,
                    "WARNING",
                    "history.update_failed",
                    "文本修改未能写入历史记录",
                    session_id=session_id,
                )
                return False
            should_update_correction = (
                item.tracking_status == "edited"
                or normalized == item.original_text
                or (punctuation_only and was_edited)
            )
            if _personalization_enabled() and should_update_correction:
                _journal_correction(
                    session_id,
                    item,
                    item.original_text if punctuation_only else normalized,
                )
            return True
    return False


def clear_finalized_history() -> int | None:
    """Clear the rolling history buffer and return the number of cleared items."""
    global _finalized_history, _history_loaded

    with _persistence_lock, _history_lock:
        _ensure_history_loaded_locked()
        cleared = len(_finalized_history)
        if not save_finalized_history([]):
            log_event(
                _LOGGER,
                "ERROR",
                "history.clear_failed",
                "清空历史记录失败，内存状态保持不变",
                item_count=cleared,
            )
            return None
        _finalized_history = []
        _history_loaded = True
    return cleared
