"""Adapt keyboard hooks and native commands to the shared recording worker."""

import asyncio
import logging
import os
import queue
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, cast

import comtypes

import keyboard
from src.infra.config import config as Config
from src.pipeline.channels import DictationChannels
from src.infra.gui_output import gui_event
from src.infra.runtime_logging import log_event
from src.keyboard.hotkey_timing import SLOW_MS, debug_log
from src.keyboard.interaction import EscapeAction, RecordingAction, ShortcutInteraction
from src.keyboard.recording_controller import RecordingController
from src.polish.context_settings import toggle_textbox_context_enabled
from src.transcribe.events import RecordingMode

_LOGGER = logging.getLogger("capswriter.keyboard.shortcut_handler")
keys = ShortcutInteraction()
_debug_action_count = 0


@dataclass(frozen=True)
class _RecordingAction:
    callback: Callable[[], None]
    completion: Future[None]


_record_shortcut_events: queue.SimpleQueue[
    tuple[RecordingMode, keyboard.KeyboardEvent] | _RecordingAction | None
] = queue.SimpleQueue()
_record_shortcut_worker: threading.Thread | None = None
_record_shortcut_worker_lock = threading.Lock()
_worker_closing = False


def shortcut_correct(e: keyboard.KeyboardEvent, shortcut: str | None = None) -> bool:
    # 在我的 Windows 电脑上，left ctrl 和 right ctrl 的 keycode 都是一样的，
    # keyboard 库按 keycode 判断触发
    # 即便设置 right ctrl 触发，在按下 left ctrl 时也会触发
    # 不过，虽然两个按键的 keycode 一样，但事件 e.name 是不一样的
    # 在这里加一个判断，如果 e.name 不是我们期待的按键，就返回
    keyboard_api = cast(Any, keyboard)
    key_expect = keyboard_api.normalize_name(
        shortcut or Config.speech_recognition_shortcut
    ).replace("left ", "")
    key_name = e.name or ""
    key_actual = key_name.replace("left ", "")
    return key_expect == key_actual


def launch_task(
    recording_mode: RecordingMode = RecordingMode.POLISH,
    *,
    feedback_id: str | None = None,
) -> None:
    controller.start(recording_mode, feedback_id=feedback_id)


def finish_task() -> None:
    controller.finish()


def cancel_task() -> None:
    owner = controller.channels.capture.recording_id
    if owner is not None:
        controller.cancel(owner)


def _execute(
    action: RecordingAction, mode: RecordingMode, *, feedback_id: str | None = None
) -> None:
    if action is RecordingAction.START:
        if feedback_id:
            launch_task(mode, feedback_id=feedback_id)
        else:
            launch_task(mode)
    elif action is RecordingAction.FINISH:
        finish_task()


def toggle_recording(
    mode: RecordingMode, *, target_active: bool, feedback_id: str | None = None
) -> None:
    """Apply the state planned by the native command loop on the COM worker."""
    action = RecordingAction.START if target_active else RecordingAction.FINISH
    _execute(action, mode, feedback_id=feedback_id)


def record_shortcut_handler(
    e: keyboard.KeyboardEvent, recording_mode: RecordingMode = RecordingMode.POLISH
) -> None:
    global _debug_action_count
    _debug_action_count += 1
    event_time = getattr(e, "time", None)
    event_lag_ms = (
        max(0.0, (time.time() - float(event_time)) * 1000.0) if event_time else None
    )
    lag_text = f" lag={event_lag_ms:.1f}ms" if event_lag_ms is not None else ""
    debug_log(
        f"event#{_debug_action_count} type={e.event_type} name={e.name}{lag_text} "
        f"mode={recording_mode} recording={controller.channels.capture.active}",
        force=(event_lag_ms is not None and event_lag_ms >= SLOW_MS),
    )

    shortcut = (
        "f16"
        if recording_mode is RecordingMode.TRANSLATE
        else Config.speech_recognition_shortcut
    )
    if not shortcut_correct(e, shortcut):
        return

    action = keys.record(
        recording_mode, e.event_type or "", capturing=controller.channels.capture.active
    )
    _execute(action, recording_mode)


def _process_record_shortcut_events() -> None:
    # Native commands and recording-key start/stop actions share one COM
    # worker, keeping their mute/unmute pairs on the same thread.
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    try:
        while True:
            item = _record_shortcut_events.get()
            if item is None:
                return
            if isinstance(item, _RecordingAction):
                if not item.completion.set_running_or_notify_cancel():
                    continue
                try:
                    item.callback()
                except Exception as exc:
                    item.completion.set_exception(exc)
                    _LOGGER.exception("处理原生录音命令失败")
                else:
                    item.completion.set_result(None)
            else:
                recording_mode, event = item
                try:
                    record_shortcut_handler(event, recording_mode)
                except Exception:
                    _LOGGER.exception("处理录音快捷键失败")
    finally:
        comtypes.CoUninitialize()


def _ensure_record_shortcut_worker() -> None:
    global _record_shortcut_worker
    with _record_shortcut_worker_lock:
        if _worker_closing:
            return
        if _record_shortcut_worker is None or not _record_shortcut_worker.is_alive():
            _record_shortcut_worker = threading.Thread(
                target=_process_record_shortcut_events,
                name="capswriter-record-shortcut",
                daemon=True,
            )
            _record_shortcut_worker.start()


def queue_recording_action(callback: Callable[[], None]) -> Future[None]:
    """Accept a control action; completion is separate from queue acceptance."""
    _ensure_record_shortcut_worker()
    completion: Future[None] = Future()
    with _record_shortcut_worker_lock:
        if _worker_closing:
            completion.cancel()
        else:
            _record_shortcut_events.put(_RecordingAction(callback, completion))
    return completion


async def shutdown_recording_worker() -> None:
    """Drain accepted COM actions, including audio restoration, before uninitializing."""
    global _worker_closing
    with _record_shortcut_worker_lock:
        worker = _record_shortcut_worker
        if not _worker_closing:
            _worker_closing = True
            if worker is not None and worker.is_alive():
                _record_shortcut_events.put(None)
    while worker is not None and worker.is_alive():
        await asyncio.sleep(0.01)


async def run_recording_action(callback: Callable[[], None]) -> None:
    """Serialize native controls with hooks without blocking the asyncio loop."""
    completion = queue_recording_action(callback)
    await asyncio.wrap_future(completion)


async def stop_recording() -> None:
    """Restore audio on its COM worker, including a start/finish still in flight."""
    worker = _record_shortcut_worker
    if controller.channels.capture.active or (worker is not None and worker.is_alive()):
        completion = asyncio.wrap_future(queue_recording_action(cancel_task))
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError:
            # The COM worker still owns the cleanup and logs any late error.
            completion.add_done_callback(
                lambda done: None if done.cancelled() else done.exception()
            )
            raise


controller: RecordingController


def configure_recording(channels: DictationChannels) -> None:
    global controller, _worker_closing
    _worker_closing = False
    controller = RecordingController(
        lambda callback: queue_recording_action(callback), channels=channels
    )


def request_abandon_current_task() -> Future[None]:
    """Signal now. Restore on the original worker unless ownership changed."""
    owner = controller.signal_abandon()

    def restore_audio() -> None:
        if owner is not None and controller.channels.dictation.owner_id == owner:
            # Auto-repeat still belongs to the physical press until key-up.
            controller.restore_abandoned(owner)

    return queue_recording_action(restore_audio)


def _queue_record_shortcut(
    e: keyboard.KeyboardEvent, recording_mode: RecordingMode
) -> bool:
    with _record_shortcut_worker_lock:
        if not _worker_closing:
            _record_shortcut_events.put((recording_mode, e))
    return False


def _suppress_record_shortcut(e: keyboard.KeyboardEvent) -> bool:
    return _queue_record_shortcut(e, RecordingMode.POLISH)


def _suppress_translation_shortcut(e: keyboard.KeyboardEvent) -> bool:
    return _queue_record_shortcut(e, RecordingMode.TRANSLATE)


def _normalize_shortcut_name(shortcut: str) -> str:
    keyboard_api = cast(Any, keyboard)
    try:
        return keyboard_api.normalize_name(shortcut).replace("left ", "").strip()
    except Exception:
        return shortcut.strip().lower()


def native_record_shortcut_matches(shortcut: str | None = None) -> bool:
    native_shortcut = os.environ.get("CAPSWRITER_NATIVE_HOTKEY", "")
    requested = _normalize_shortcut_name(shortcut or Config.speech_recognition_shortcut)
    if requested != "f16" and requested != _normalize_shortcut_name(
        Config.speech_recognition_shortcut
    ):
        return False
    return requested in {
        _normalize_shortcut_name(value)
        for value in native_shortcut.split(",")
        if value.strip()
    }


def textbox_context_toggle_handler(e: keyboard.KeyboardEvent) -> None:
    if not keys.toggle_context(e.event_type or ""):
        return
    enabled = toggle_textbox_context_enabled()
    if enabled is None:
        log_event(
            _LOGGER,
            "ERROR",
            "textbox_context.toggle_failed",
            "切换附加文本框上下文失败",
        )
        return

    gui_event("context_toggle", target="textbox_context", enabled=enabled)
    log_event(
        _LOGGER,
        "INFO",
        "textbox_context.toggled",
        "附加文本框上下文已切换",
        enabled=enabled,
    )


def escape_abort_handler(e: keyboard.KeyboardEvent) -> bool:
    action = keys.escape(
        e.event_type or "",
        busy=controller.channels.capture.active or controller.channels.dictation.busy,
    )
    if action is not EscapeAction.CANCEL:
        return action is EscapeAction.PASS

    request_abandon_current_task()
    gui_event(
        "log_event",
        level="INFO",
        event="transcription.abandon_requested",
        message="已请求放弃当前任务",
        event_id=str(uuid.uuid4()),
        fields={},
    )
    return False


_unbind: list[Callable[[], None]] = []


def _bind_key(key: str, callback: Callable, *, suppress: bool) -> None:
    remove = keyboard.hook_key(key, callback, suppress=suppress)
    _unbind.append(remove)


def unbind_shortcuts() -> None:
    while _unbind:
        remove = _unbind.pop()
        try:
            remove()
        except Exception:
            _LOGGER.exception("解除快捷键绑定失败")


def bond_shortcut():
    _ensure_record_shortcut_worker()
    if not native_record_shortcut_matches():
        _bind_key(
            Config.speech_recognition_shortcut, _suppress_record_shortcut, suppress=True
        )
    if Config.translation_shortcut_enabled and not native_record_shortcut_matches(
        "f16"
    ):
        _bind_key("f16", _suppress_translation_shortcut, suppress=True)

    _bind_key("esc", escape_abort_handler, suppress=True)

    toggle_shortcut = Config.toggle_textbox_context_shortcut.strip()
    if not toggle_shortcut:
        return

    if _normalize_shortcut_name(toggle_shortcut) in {
        _normalize_shortcut_name(Config.speech_recognition_shortcut),
        _normalize_shortcut_name("f16"),
    }:
        log_event(
            _LOGGER,
            "WARNING",
            "textbox_context.shortcut_conflict",
            "文本框上下文快捷键与录音快捷键冲突，已跳过绑定",
        )
        return

    try:
        _bind_key(toggle_shortcut, textbox_context_toggle_handler, suppress=False)
    except Exception:
        _LOGGER.exception("绑定文本框上下文快捷键失败")
