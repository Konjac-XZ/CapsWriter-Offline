"""User lexicon helpers.

Loads ``config/user_lexicon.yaml`` and exposes helpers that format the word
list for injection into ASR prompts and LLM polish messages.  The file is
read fresh on every call so edits take effect without restarting the client.
"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from typing import Optional

import yaml

from src.infra.runtime_logging import log_event, log_exception


_LOGGER = logging.getLogger("capswriter.lexicon")
_lexicon_cache: tuple[str, ...] | None = None
_lexicon_degraded = False
_lexicon_lock = threading.Lock()


def _get_root_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def _lexicon_path() -> Path:
    return _get_root_dir() / "config" / "user_lexicon.yaml"


def parse_words(source: str) -> tuple[str, ...]:
    """Parse one coherent file snapshot, without falling back to cached words."""
    data = yaml.safe_load(source)
    if data is None:
        return ()
    if not isinstance(data, dict):
        raise ValueError("lexicon root must be a mapping")
    words = data.get("words")
    if words is None:
        return ()
    if not isinstance(words, list):
        raise ValueError("lexicon words must be a list")
    return tuple(str(w).strip() for w in words if str(w).strip())


def load_words() -> list[str]:
    """Load live words, retaining the last good list when a reload fails."""
    global _lexicon_cache, _lexicon_degraded
    path = _lexicon_path()
    try:
        loaded = parse_words(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # The lexicon is optional; absence is the normal empty default.
        loaded = ()
    except Exception as exc:
        with _lexicon_lock:
            cached = _lexicon_cache
            first_failure = not _lexicon_degraded
            _lexicon_degraded = True
        if first_failure:
            log_exception(
                _LOGGER,
                "WARNING",
                "lexicon.reload_failed",
                "用户词库加载失败，保留最近一次有效内容",
                exc,
                lexicon_file=path.name,
                has_last_known_good=cached is not None,
            )
        return list(cached or ())

    with _lexicon_lock:
        recovered = _lexicon_degraded
        _lexicon_cache = loaded
        _lexicon_degraded = False
    if recovered:
        log_event(
            _LOGGER,
            "INFO",
            "lexicon.reload_recovered",
            "用户词库已恢复加载",
            word_count=len(loaded),
        )
    return list(loaded)


def get_hot_word_block() -> str:
    """Return a ``<hot-word>`` XML block for appending to ASR prompts.

    Returns an empty string when the lexicon is empty.
    """
    words = load_words()
    if not words:
        return ""
    lines = "\n".join(f"- {w}" for w in words)
    return f"\n\n<hot-word>\n\n{lines}\n\n</hot-word>"


def get_lexicon_user_message() -> Optional[str]:
    """Return a user-role message carrying the lexicon for LLM polish context.

    Returns ``None`` when the lexicon is empty.
    """
    words = load_words()
    if not words:
        return None
    word_list = "\n".join(words)
    return f"# 用户词库\n\n以下是用户自定义词库，仅供校对参考：\n{word_list}"
