import asyncio
import ctypes
import logging
import platform
from collections.abc import Callable

import clipman
import keyboard

from src.infra.config import config as Config


_LOGGER = logging.getLogger("capswriter.pipeline.type_result")


class PartialInputError(RuntimeError):
    """Some simulated keystrokes were dispatched before losing the target."""


def _clipboard_sequence() -> int | None:
    """Detect an intervening Windows copy, including a copy of identical text."""
    if platform.system() != "Windows":
        return None
    try:
        return ctypes.windll.user32.GetClipboardSequenceNumber() or None
    except (AttributeError, OSError):
        return None


def _restore_if_owned(text: str, original: str, sequence: int | None) -> None:
    try:
        if clipman.get() != text:
            return
        if sequence is not None and _clipboard_sequence() != sequence:
            return
        clipman.set(original)
    except Exception:
        # Failure here says nothing about the already dispatched paste.
        _LOGGER.warning("恢复剪贴板失败", exc_info=True)


async def type_result(
    text: str, *, allow_input: Callable[[], bool] | None = None
) -> bool:
    # 模拟粘贴
    if Config.paste:
        saved_clipboard = None
        restore = Config.restore_clipboard_after_paste

        # 保存剪切板
        try:
            # 初始化剪贴板模块
            clipman.init()
            saved_clipboard = clipman.get()
        except (clipman.exceptions.ClipmanBaseException, OSError):
            _LOGGER.warning("读取剪贴板失败，继续执行上屏", exc_info=True)

        if allow_input is not None and not allow_input():
            return False
        clipman.set(text)
        sequence = _clipboard_sequence()

        # Clipboard access may have blocked while focus or cancellation changed.
        if allow_input is not None and not allow_input():
            if saved_clipboard is not None:
                _restore_if_owned(text, saved_clipboard, sequence)
            return False
        # 粘贴结果
        if platform.system() == "Darwin":  # Mac
            keyboard.press(55)
            keyboard.press(9)
            keyboard.release(55)
            keyboard.release(9)
        else:
            keyboard.send("ctrl + v")

        # 还原剪贴板
        if restore and saved_clipboard is not None:
            await asyncio.sleep(0.3)
            _restore_if_owned(text, saved_clipboard, sequence)

    # 模拟打印
    else:
        for offset in range(0, len(text), 16):
            if offset:
                await asyncio.sleep(0)
            if allow_input is not None and not allow_input():
                if offset:
                    raise PartialInputError(
                        f"Input interrupted after {offset} characters"
                    )
                return False
            keyboard.write(text[offset : offset + 16])
    return True
