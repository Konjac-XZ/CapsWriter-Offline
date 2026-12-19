"""Recognize ChatGPT's unaccepted prediction in a Chromium TSF snapshot."""

import asyncio
import ctypes
from ctypes import wintypes
import logging

from src.polish.active_textbox_state import get_active_textbox_state

from .context_snapshot import TsfContextSnapshot, decode_context_snapshot

_LOGGER = logging.getLogger("capswriter.tsf.chatgpt_prediction")
_BROWSERS = {"roxychrome.exe", "chrome.exe", "msedge.exe"}
_SEPARATORS = ("\ufffc\n", "\ufffc\n\n")


def has_prediction_shape(
    payload: str, process_id: int, process_name: str | None
) -> bool:
    # BEGIN already acquired a context. Avoid decoding every host's full text
    # on the preview path, and never use an earlier recording's snapshot here.
    if not payload.endswith(_SEPARATORS):
        return False
    try:
        snapshot = decode_context_snapshot(
            payload, process_id=process_id, process_name=process_name
        )
    except ValueError:
        return False
    return is_prediction_candidate(snapshot)


def is_prediction_candidate(snapshot: TsfContextSnapshot) -> bool:
    # ProseMirror inserts an IMG separator after the non-editable prediction.
    pos = snapshot.caret_offset
    return (
        (snapshot.process_name or "").casefold() in _BROWSERS
        and snapshot.process_id > 0
        and pos > 0
        and snapshot.selection_start == snapshot.selection_end == pos
        and snapshot.text[pos:] in _SEPARATORS
        and not any(c in snapshot.text[:pos] for c in "\ufffc\r\n")
        and bool(snapshot.text[:pos].strip())
    )


async def focused_chatgpt_composer(process_id: int) -> bool:
    try:
        state = await asyncio.wait_for(
            asyncio.to_thread(get_active_textbox_state), timeout=0.15
        )
    except (TimeoutError, OSError, RuntimeError):
        return False
    return bool(
        state
        and state.source == "uia"
        and state.process_id == process_id
        and state.has_keyboard_focus
        and state.is_enabled is True
        and state.is_password is False
        and "ProseMirror" in (state.control_class_name or "").split()
        and "chatgpt" in (state.control_name or "").casefold()
    )


def notify_ime_start(focus: int) -> bool:
    # The web editor hides its prediction on keydown(229) until the next frame
    # or compositionend. A speech TIP starts without a physical IME keystroke.
    # Target only the verified HWND. Never inject text or accept the prediction.
    try:
        post = ctypes.windll.user32.PostMessageW
        hwnd = wintypes.HWND(focus)
        vk_processkey = 0xE5
        if not post(hwnd, 0x0100, vk_processkey, wintypes.LPARAM(1)):
            return False
        return bool(post(hwnd, 0x0101, vk_processkey, wintypes.LPARAM(0xC0000001)))
    except (AttributeError, OSError):
        _LOGGER.debug("ChatGPT IME notification unavailable", exc_info=True)
        return False
