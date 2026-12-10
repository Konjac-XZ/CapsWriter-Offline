import asyncio
import logging
import os
import queue
import threading
import time
import uuid
from contextlib import contextmanager
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import keyboard
import comtypes
from pycaw.pycaw import AudioUtilities

from src.infra.cosmic import Cosmic
from src.infra.async_submission import submit_coroutine_threadsafe
from src.keyboard.pause_other_audio import audio_playering_app_name
from src.audio.send_audio import send_audio
from src.audio.stream import stream_start, stream_stop
from src.infra.config import config as Config
from src.infra.gui_output import gui_event
from src.infra.my_status import Status
from src.infra.runtime_logging import log_event
from src.polish.context_settings import toggle_textbox_context_enabled
from src.transcribe.events import RecordingMode

_LOGGER = logging.getLogger("capswriter.keyboard.shortcut_handler")
task: Any | None = None
status = Status("开始录音", spinner="point")
unpause_needed = False
record_shortcut_pressed = False
translation_shortcut_pressed = False
textbox_context_toggle_pressed = False
escape_abort_pressed = False
sessions = []
_debug_action_count = 0
_DEBUG_SLOW_MS = 250.0
_FEEDBACK_AUDIO_PROCESS_NAMES = frozenset({"ffplay.exe", "capswriter.winui.exe"})


@dataclass(frozen=True)
class _RecordingAction:
    callback: Callable[[], None]
    completion: Future[None]


_record_shortcut_events: queue.SimpleQueue[
    tuple[RecordingMode, keyboard.KeyboardEvent] | _RecordingAction
] = queue.SimpleQueue()
_record_shortcut_worker: threading.Thread | None = None
_record_shortcut_worker_lock = threading.Lock()
_recording_feedback_lock = threading.Lock()


def _debug_enabled(force: bool = False) -> bool:
    if force:
        return True
    try:
        from src.transcribe.qwen_audio_legacy.settings import (
            should_show_realtime_logs,
        )

        return should_show_realtime_logs()
    except Exception:
        return False


def _debug_log(message: str, *, force: bool = False) -> None:
    if not _debug_enabled(force):
        return
    _LOGGER.debug("[timing][hotkey] %s", message)


@contextmanager
def _timed_step(name: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        _debug_log(
            f"{name} {elapsed_ms:.1f}ms",
            force=elapsed_ms >= _DEBUG_SLOW_MS,
        )


def _task_is_running(task_obj: Any) -> bool:
    try:
        return task_obj is not None and not task_obj.done()
    except Exception:
        return False


def _has_unfinished_nonrecording_task() -> bool:
    if Cosmic.on:
        return False
    return (
        bool(getattr(Cosmic, "active_task_id", None))
        or bool(getattr(Cosmic, "transcribe_busy", False))
        or _task_is_running(task)
        or _task_is_running(getattr(Cosmic, "active_send_task", None))
        or _task_is_running(getattr(Cosmic, "active_polish_task", None))
    )


def _show_processing_if_unfinished() -> None:
    # Run on the asyncio thread alongside result handling. If the previous
    # terminal event already hid its overlay, do not bring it back.
    if _has_unfinished_nonrecording_task():
        _emit_status_overlay("show", "transcribing")


def _cancel_async_task(task_obj: Any) -> None:
    if not _task_is_running(task_obj):
        return
    try:
        if Cosmic.loop is not None:
            Cosmic.loop.call_soon_threadsafe(task_obj.cancel)
        else:
            task_obj.cancel()
    except Exception:
        pass


def _safe_session_process_name(session) -> str | None:
    process = getattr(session, "Process", None)
    if not process:
        return None
    try:
        return process.name()
    except Exception:
        return None


def _is_feedback_audio_process(process_name: str | None) -> bool:
    return (
        process_name is not None
        and process_name.casefold() in _FEEDBACK_AUDIO_PROCESS_NAMES
    )


def _emit_status_overlay(
    action: str, state: str | None = None, *, feedback_id: str | None = None
) -> None:
    if not Config.show_listening_overlay:
        return
    try:
        payload = {"action": action, "emitted_at": time.time()}
        if state:
            payload["state"] = state
        if feedback_id:
            payload["feedback_id"] = feedback_id
        gui_event("status_overlay", **payload)
    except Exception:
        pass


def _active_provider_uses_streaming_input() -> bool:
    try:
        from src.provider.provider_config import provider_manager
        from src.provider.domain import InputMode

        model = provider_manager.get_active_model()
        return model is not None and model.input_mode is InputMode.LIVE_AUDIO
    except Exception:
        return False


def shortcut_correct(e: keyboard.KeyboardEvent, shortcut: str | None = None):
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
    if key_expect != key_actual:
        return False
    return True


def mute_all_sessions():
    global sessions
    with _timed_step("mute:GetAllSessions"):
        sessions = AudioUtilities.GetAllSessions()
    muted_count = 0
    feedback_skipped = 0
    for session in sessions:
        process_name = _safe_session_process_name(session)
        if _is_feedback_audio_process(process_name):
            feedback_skipped += 1
            continue
        try:
            volume = session.SimpleAudioVolume
            volume.SetMute(1, None)
            muted_count += 1
        except Exception:
            continue
    _debug_log(
        f"mute:sessions total={len(sessions)} muted={muted_count} "
        f"feedback_skipped={feedback_skipped}"
    )


def unmute_all_sessions():
    global sessions
    unmuted_count = 0
    feedback_skipped = 0
    for session in sessions:
        process_name = _safe_session_process_name(session)
        if _is_feedback_audio_process(process_name):
            feedback_skipped += 1
            continue
        try:
            volume = session.SimpleAudioVolume
            volume.SetMute(0, None)
            unmuted_count += 1
        except Exception:
            continue
    _debug_log(
        f"unmute:sessions total={len(sessions)} unmuted={unmuted_count} "
        f"feedback_skipped={feedback_skipped}"
    )


def launch_task(
    recording_mode: RecordingMode = RecordingMode.POLISH,
    *,
    feedback_id: str | None = None,
):
    global task, unpause_needed
    action_start = time.perf_counter()
    with _timed_step("launch:abandon_unfinished_check"):
        if _has_unfinished_nonrecording_task():
            # The previous recording has already stopped, but its single
            # queue consumer is still committing realtime audio or polishing
            # the result. Starting another consumer here lets the two tasks
            # split begin/data/finish messages and leaves one task without a
            # bound model. Keep the current task intact until it publishes its
            # final result.
            loop = Cosmic.loop
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(_show_processing_if_unfinished)
            else:
                _show_processing_if_unfinished()
            log_event(
                _LOGGER,
                "WARNING",
                "transcription.start_deferred",
                "上一条录音仍在处理中，请稍候",
            )
            return

    Cosmic.abandon_requested = False
    Cosmic.active_task_id = None
    feedback_fields = {"feedback_id": feedback_id} if feedback_id else {}
    # 开始任务时播放提示音
    if Config.play_start_music:
        with _timed_step("launch:play_start_music_import"):
            from src.keyboard.play_music import play_feedback_sound

        with _timed_step("launch:play_start_music"):
            play_feedback_sound(
                "start",
                Config.start_music_path,
                Config.start_music_volume,
                **feedback_fields,
            )

    # 记录开始时间
    t1 = time.time()

    # 将开始标志放入队列
    if Cosmic.loop is None:
        return
    from src.audio.recording import (
        begin_recording,
        capture_lock,
        end_recording,
        recording_id,
    )

    def show_listening(expected_id: str, captured_at: float) -> None:
        with _recording_feedback_lock:
            with capture_lock:
                if recording_id() != expected_id or Cosmic.abandon_requested:
                    return
            status.start()
            _emit_status_overlay("show", "listening", **feedback_fields)
            log_event(
                _LOGGER,
                "INFO",
                "recording.listening_started",
                "正在聆听……",
                forward_to_gui=True,
                started_at=t1,
                input_ready_at=captured_at,
                key_to_listening_ms=max(0.0, (time.time() - t1) * 1000.0),
                **feedback_fields,
            )

    with _recording_feedback_lock:
        with _timed_step("launch:queue_begin"):
            begin_recording(t1, on_input_ready=show_listening)
        _emit_status_overlay("show", "starting", **feedback_fields)

    try:
        with _timed_step("launch:stream_start"):
            reused = stream_start()
        _debug_log(f"launch:stream_reused={str(reused).lower()}")
        log_event(
            _LOGGER,
            "DEBUG",
            "recording.stream_started" if reused else "recording.waiting_for_input",
            "录音流已启动" if reused else "等待默认输入设备就绪",
            stream_reused=reused,
            key_to_stream_started_ms=max(0.0, (time.time() - t1) * 1000.0),
        )
    except Exception as exc:
        with _recording_feedback_lock:
            end_recording("cancel", time.time())
            status.stop()
            _emit_status_overlay("hide")
        _LOGGER.error(
            "无法启动麦克风录音流 error_type=%s",
            type(exc).__name__,
            exc_info=True,
        )
        return

    finally:
        # Always consume the queued begin/data/cancel messages, including when
        # stream startup failed, so they cannot leak into the next recording.
        with _timed_step("launch:create_send_audio_task"):
            task = submit_coroutine_threadsafe(
                send_audio(recording_mode),
                Cosmic.loop,
                operation="shortcut.send_audio",
            )

    # 录音时静音其他音频播放
    if Config.mute_other_audio:
        with _timed_step("launch:mute_all_sessions"):
            mute_all_sessions()

    # 录音时暂停其他音频播放 且 有音频正在播放
    if Config.pause_other_audio and not unpause_needed:
        with _timed_step("launch:audio_playering_app_name"):
            process_name = audio_playering_app_name(_FEEDBACK_AUDIO_PROCESS_NAMES)
        if process_name and not _is_feedback_audio_process(process_name):
            with _timed_step("launch:keyboard_play_pause"):
                keyboard.send("play/pause")
            unpause_needed = True

    total_ms = (time.perf_counter() - action_start) * 1000.0
    _debug_log(f"launch end total={total_ms:.1f}ms", force=total_ms >= _DEBUG_SLOW_MS)


def cancel_task():
    action_start = time.perf_counter()
    from src.audio.recording import end_recording

    # 通知停止录音，关掉滚动条
    with _recording_feedback_lock:
        end_recording("cancel", time.time())
        with _timed_step("cancel:status_stop"):
            status.stop()
        with _timed_step("cancel:overlay_hide"):
            _emit_status_overlay("hide")

    # 取消音频静音
    if Config.mute_other_audio:
        with _timed_step("cancel:unmute_all_sessions"):
            unmute_all_sessions()

    # 取消音频暂停
    global unpause_needed
    if Config.pause_other_audio and unpause_needed:
        with _timed_step("cancel:keyboard_play_pause"):
            keyboard.send("play/pause")
        unpause_needed = False

    if Config.only_enable_microphones_when_pressed_record_shortcut:
        with _timed_step("cancel:stream_stop"):
            stream_stop()
    total_ms = (time.perf_counter() - action_start) * 1000.0
    _debug_log(f"cancel end total={total_ms:.1f}ms", force=total_ms >= _DEBUG_SLOW_MS)


def _signal_abandon_current_task() -> None:
    """Make cancellation visible immediately, without waiting for Core Audio."""
    Cosmic.abandon_requested = True
    active_task_id = getattr(Cosmic, "active_task_id", None)
    if active_task_id:
        Cosmic.abandoned_task_ids.add(str(active_task_id))

    task_attrs = ["active_polish_task"]
    if not Cosmic.on:
        task_attrs.append("active_send_task")
    for attr_name in task_attrs:
        _cancel_async_task(getattr(Cosmic, attr_name, None))


def abandon_current_task() -> None:
    _signal_abandon_current_task()
    _restore_abandoned_recording()


def _restore_abandoned_recording() -> None:
    global record_shortcut_pressed, translation_shortcut_pressed

    if Cosmic.on:
        cancel_task()
    else:
        status.stop()
        _emit_status_overlay("hide")
        if Config.mute_other_audio:
            unmute_all_sessions()

        global unpause_needed
        if Config.pause_other_audio and unpause_needed:
            keyboard.send("play/pause")
            unpause_needed = False

    record_shortcut_pressed = False
    translation_shortcut_pressed = False

    from src.keyboard.play_music import play_feedback_sound

    play_feedback_sound(
        "cancel",
        Path("assets/SpeechDisambiguation.wav"),
        "100",
    )


def finish_task():
    global task
    action_start = time.perf_counter()

    # 通知停止录音，关掉滚动条
    from src.audio.recording import end_recording

    stopped_at = time.time()
    with _recording_feedback_lock:
        if Cosmic.loop is not None:
            # Publish before the finish boundary can reach the asyncio consumer.
            # A short recording can otherwise hide first, then get shown forever.
            with _timed_step("finish:overlay_show_transcribing"):
                _emit_status_overlay("show", "transcribing")
        end_recording("finish", stopped_at)
    with _timed_step("finish:status_stop"):
        status.stop()
    if Cosmic.loop is None:
        _emit_status_overlay("hide")
        return

    # 取消音频静音
    if Config.mute_other_audio:
        with _timed_step("finish:unmute_all_sessions"):
            unmute_all_sessions()

    # 结束任务时播放提示音
    if Config.play_stop_music:
        with _timed_step("finish:play_stop_music_import"):
            from src.keyboard.play_music import play_feedback_sound

        with _timed_step("finish:play_stop_music"):
            play_feedback_sound(
                "stop",
                Config.stop_music_path,
                Config.stop_music_volume,
            )

    # 取消音频暂停
    global unpause_needed
    if Config.pause_other_audio and unpause_needed:
        with _timed_step("finish:keyboard_play_pause"):
            keyboard.send("play/pause")
        unpause_needed = False
    if Config.only_enable_microphones_when_pressed_record_shortcut:
        with _timed_step("finish:stream_stop"):
            stream_stop()
    total_ms = (time.perf_counter() - action_start) * 1000.0
    _debug_log(f"finish end total={total_ms:.1f}ms", force=total_ms >= _DEBUG_SLOW_MS)


# ==================== 绑定 handler ===============================


def record_shortcut_handler(
    e: keyboard.KeyboardEvent, recording_mode: RecordingMode = RecordingMode.POLISH
) -> None:
    global _debug_action_count, record_shortcut_pressed, translation_shortcut_pressed
    _debug_action_count += 1
    event_time = getattr(e, "time", None)
    event_lag_ms = (
        max(0.0, (time.time() - float(event_time)) * 1000.0) if event_time else None
    )
    lag_text = f" lag={event_lag_ms:.1f}ms" if event_lag_ms is not None else ""
    _debug_log(
        f"event#{_debug_action_count} type={e.event_type} name={e.name}{lag_text} "
        f"record_shortcut_pressed={record_shortcut_pressed} recording={bool(Cosmic.on)}",
        force=(event_lag_ms is not None and event_lag_ms >= _DEBUG_SLOW_MS),
    )

    shortcut = (
        "f16"
        if recording_mode is RecordingMode.TRANSLATE
        else Config.speech_recognition_shortcut
    )
    if not shortcut_correct(e, shortcut):
        return

    if e.event_type == keyboard.KEY_UP:
        if recording_mode is RecordingMode.TRANSLATE:
            translation_shortcut_pressed = False
        else:
            record_shortcut_pressed = False
        return
    pressed = (
        translation_shortcut_pressed
        if recording_mode is RecordingMode.TRANSLATE
        else record_shortcut_pressed
    )
    if e.event_type != keyboard.KEY_DOWN or pressed:
        return

    if recording_mode is RecordingMode.TRANSLATE:
        translation_shortcut_pressed = True
    else:
        record_shortcut_pressed = True
    if Cosmic.on:
        finish_task()
    else:
        launch_task(recording_mode)


def _process_record_shortcut_events() -> None:
    # Native commands and recording-key start/stop actions share one COM
    # worker, keeping their mute/unmute pairs on the same thread.
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    try:
        while True:
            item = _record_shortcut_events.get()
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
    _record_shortcut_events.put(_RecordingAction(callback, completion))
    return completion


async def run_recording_action(callback: Callable[[], None]) -> None:
    """Serialize native controls with hooks without blocking the asyncio loop."""
    completion = queue_recording_action(callback)
    await asyncio.wrap_future(completion)


def request_abandon_current_task() -> Future[None]:
    """Cancel now; serialize restoration for this recording, even before submit."""
    from src.audio.recording import capture_lock

    with capture_lock:
        owner = Cosmic.recording_owner
        _signal_abandon_current_task()

    def restore_audio() -> None:
        # begin_recording publishes this identity before opening the stream;
        # the consumer Future may not exist yet when Esc is pressed.
        if Cosmic.recording_owner == owner:
            _restore_abandoned_recording()

    return queue_recording_action(restore_audio)


def _queue_record_shortcut(
    e: keyboard.KeyboardEvent, recording_mode: RecordingMode
) -> bool:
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
    global textbox_context_toggle_pressed

    if e.event_type == keyboard.KEY_UP:
        textbox_context_toggle_pressed = False
        return
    if e.event_type != keyboard.KEY_DOWN or textbox_context_toggle_pressed:
        return

    textbox_context_toggle_pressed = True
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
    global escape_abort_pressed

    if e.event_type == keyboard.KEY_UP:
        suppress = escape_abort_pressed
        escape_abort_pressed = False
        return not suppress
    if e.event_type != keyboard.KEY_DOWN:
        return True
    if escape_abort_pressed:
        return False
    if not Cosmic.on and not _has_unfinished_nonrecording_task():
        return True

    escape_abort_pressed = True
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


def bond_shortcut():
    _ensure_record_shortcut_worker()
    if not native_record_shortcut_matches():
        keyboard.hook_key(
            Config.speech_recognition_shortcut, _suppress_record_shortcut, suppress=True
        )
    if Config.translation_shortcut_enabled and not native_record_shortcut_matches(
        "f16"
    ):
        keyboard.hook_key("f16", _suppress_translation_shortcut, suppress=True)

    keyboard.hook_key("esc", escape_abort_handler, suppress=True)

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
        keyboard.hook_key(
            toggle_shortcut, textbox_context_toggle_handler, suppress=False
        )
    except Exception:
        _LOGGER.exception("绑定文本框上下文快捷键失败")
