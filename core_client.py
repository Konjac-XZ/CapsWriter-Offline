# coding: utf-8
import asyncio
import logging
import os
import signal
import sys
from collections.abc import Mapping
from pathlib import Path
from platform import system
from typing import cast

import colorama


def _configure_protocol_standard_streams() -> None:
    """Make the v2 pipe byte contract independent of the Windows ANSI code page."""
    if os.getenv("CAPSWRITER_GUI_PROTOCOL", "").strip() != "2":
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="strict", newline="\n")


_configure_protocol_standard_streams()

from src.infra.env_loader import load_dotenv_files

_bootstrap_error: BaseException | None = None
try:
    load_dotenv_files()
except Exception as exc:
    _bootstrap_error = exc

from src.infra.runtime_logging import (
    configure_runtime_logging,
    log_event,
    log_exception,
)

_logging_session = configure_runtime_logging("core")
_LOGGER = logging.getLogger("capswriter.core")
if _bootstrap_error is not None:
    log_exception(
        _LOGGER,
        "WARNING",
        "bootstrap.environment_load_failed",
        "环境变量文件加载失败，继续使用默认配置",
        _bootstrap_error,
    )

from src.infra.application_runtime import ApplicationRuntime
from src.pipeline.channels import DictationChannels

from src.pipeline.recv_result import recv_result
from src.pipeline.shutdown import shutdown_dictation
from src.keyboard.shortcut_handler import (
    bond_shortcut,
    configure_recording,
    shutdown_recording_worker,
    request_abandon_current_task,
    unbind_shortcuts,
)
from src.audio.control_requests import (
    ABANDON_REQUEST_PATH,
    CLEAR_HISTORY_REQUEST_PATH,
    claim_abandon_request,
    claim_clear_history_request,
    read_abandon_request,
    read_clear_history_request,
    RequestClaimState,
)
from src.audio.retry_cache import (
    RETRY_REQUEST_PATH,
    claim_retry_request,
    read_retry_request,
    RetryClaimState,
)
from src.audio.retry_request import start_retry
from src.audio.level_publisher import publish_overlay_levels
from src.audio.stream import configure_input_device, stream_close, watch_default_input
from src.polish.history import clear_finalized_history
from src.personalization.reflection import run_reflection_worker
from src.polish.vision_context import (
    get_vision_context_task,
    start_vision_context_service,
    stop_vision_context_service,
)
from src.system.memory_priority import ensure_normal_memory_priority
from src.system.process_cleanup import terminate_python_script_processes
from src.system.startup_replacement import (
    prepare_replacement_startup,
    release_startup_slot,
)
from src.infra.file_change_signal import AsyncFileChangeSignal
from src.tsf_ipc import get_tsf_speech_tip_bridge
from src.gui_api import (
    gui_protocol_enabled,
    publish_gui_snapshots,
    run_gui_command_loop,
)
from src.infra.gui_output import gui_event, gui_log_event
from src.infra.task_supervisor import ServiceHealthEvent, TaskSupervisor
from src.transcribe.api import close_provider_runtime, prepare_provider_runtime
from src.polish.llm_polish import close_polish_http_client


def _forward_diagnostic_record_to_gui(record: Mapping[str, object]) -> None:
    fields = record.get("fields")
    gui_log_event(
        str(record.get("level") or "DEBUG"),
        str(record.get("event") or "log.message"),
        str(record.get("message") or ""),
        str(record.get("event_id") or ""),
        **(dict(fields) if isinstance(fields, Mapping) else {}),
    )


if gui_protocol_enabled():
    _logging_session.set_record_listener(_forward_diagnostic_record_to_gui)
    log_event(
        _LOGGER,
        "DEBUG",
        "backend.logging_connected",
        "后端诊断日志流已连接",
    )


# 确保根目录位置正确，用相对路径加载模型
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = ROOT_DIR
os.chdir(BASE_DIR)
# BASE_DIR = os.path.dirname(__file__); os.chdir(BASE_DIR)

# 确保终端能使用 ANSI 控制字符
colorama.init()

# MacOS 的权限设置
if system() == "Darwin" and not sys.argv[1:]:
    getuid = getattr(os, "getuid", None)
    if callable(getuid) and getuid() != 0:
        _LOGGER.warning(
            "在 MacOS 上需要以管理员启动客户端才能监听键盘活动，请 sudo 启动"
        )
        input("按回车退出")
        sys.exit()
    else:
        os.umask(0o000)


def _request_id(payload: object) -> object | None:
    state = getattr(payload, "state", None)
    if state is not None and str(state) == "error":
        raise RuntimeError(
            "control request read failed"
            f" event_id={getattr(payload, 'event_id', None) or '-'}"
        )
    request = getattr(payload, "request", None)
    if request is not None:
        payload = request
    if not isinstance(payload, Mapping):
        return None
    return cast(Mapping[str, object], payload).get("request_id")


def _request_claimed(result: object, claimed_state: object) -> bool:
    state = getattr(result, "state", None)
    if str(state) == "error":
        raise RuntimeError(
            "control request claim failed"
            f" event_id={getattr(result, 'event_id', None) or '-'}"
        )
    return state is claimed_state


async def watch_control_requests(
    supervisor: TaskSupervisor, channels: DictationChannels
) -> None:
    """Handle GUI control files without continuously polling them while idle."""
    last_request_ids = {
        "retry": _request_id(read_retry_request()),
        "abandon": _request_id(read_abandon_request()),
        "clear_history": _request_id(read_clear_history_request()),
    }
    change_signal = AsyncFileChangeSignal(
        asyncio.get_running_loop(),
        (RETRY_REQUEST_PATH, ABANDON_REQUEST_PATH, CLEAR_HISTORY_REQUEST_PATH),
    )
    observer_started = False
    fallback_interval = 0.25
    try:
        try:
            change_signal.start()
            observer_started = True
        except Exception as exc:
            log_exception(
                _LOGGER,
                "WARNING",
                "control_requests.observer_unavailable",
                "控制请求文件通知不可用，已切换低频轮询",
                exc,
            )

        while supervisor.accepting:
            change_signal.clear()
            handled_request = False
            try:
                retry_request_id = _request_id(read_retry_request())
                if (
                    retry_request_id is not None
                    and retry_request_id != last_request_ids["retry"]
                ):
                    handled_request = True
                    last_request_ids["retry"] = retry_request_id
                    if _request_claimed(
                        claim_retry_request(retry_request_id), RetryClaimState.CLAIMED
                    ):
                        try:
                            start_retry(
                                f"retry_request:{retry_request_id}",
                                supervisor=supervisor,
                                channels=channels,
                            )
                        except RuntimeError as exc:
                            log_event(
                                _LOGGER,
                                "WARNING",
                                "transcription.retry_deferred",
                                str(exc),
                            )

                abandon_request_id = _request_id(read_abandon_request())
                if (
                    abandon_request_id is not None
                    and abandon_request_id != last_request_ids["abandon"]
                ):
                    handled_request = True
                    last_request_ids["abandon"] = abandon_request_id
                    if _request_claimed(
                        claim_abandon_request(abandon_request_id),
                        RequestClaimState.CLAIMED,
                    ):
                        request_abandon_current_task()

                clear_request_id = _request_id(read_clear_history_request())
                if (
                    clear_request_id is not None
                    and clear_request_id != last_request_ids["clear_history"]
                ):
                    handled_request = True
                    last_request_ids["clear_history"] = clear_request_id
                    if _request_claimed(
                        claim_clear_history_request(clear_request_id),
                        RequestClaimState.CLAIMED,
                    ):
                        cleared = clear_finalized_history()
                        if cleared is None:
                            log_event(
                                _LOGGER,
                                "ERROR",
                                "history.clear_failed",
                                "清除最近上屏消息记录失败",
                            )
                        elif cleared > 0:
                            log_event(
                                _LOGGER,
                                "INFO",
                                "history.cleared",
                                "已清除最近上屏消息记录",
                                cleared_count=cleared,
                            )
                        else:
                            log_event(
                                _LOGGER,
                                "DEBUG",
                                "history.clear_noop",
                                "最近上屏消息记录本来就是空的",
                            )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_exception(
                    _LOGGER,
                    "ERROR",
                    "control_request.watcher_failed",
                    "控制请求监听循环执行失败",
                    exc,
                )

            if observer_started:
                # A long timeout is only a safety net for lost OS notifications.
                await change_signal.wait(timeout=30.0)
            else:
                if handled_request:
                    fallback_interval = 0.25
                await asyncio.sleep(fallback_interval)
                fallback_interval = min(1.0, fallback_interval * 2.0)
    finally:
        change_signal.stop()


async def main_mic():
    if system() == "Windows":
        try:
            previous, current = ensure_normal_memory_priority()
        except (OSError, AttributeError) as exc:
            log_exception(
                _LOGGER,
                "WARNING",
                "process.memory_priority_check_failed",
                "无法检查或恢复 Python 内存优先级",
                exc,
            )
        else:
            log_event(
                _LOGGER,
                "INFO" if previous != current else "DEBUG",
                "process.memory_priority_checked",
                "已检查 Python 内存优先级",
                previous=previous,
                current=current,
            )

    loop = asyncio.get_running_loop()
    channels = DictationChannels(loop=loop)
    configure_input_device(channels.capture)
    configure_recording(channels)
    tsf_bridge = get_tsf_speech_tip_bridge()
    graceful_shutdown = asyncio.Event()

    def publish_health(event: ServiceHealthEvent) -> None:
        health_presentation = {
            "healthy": ("DEBUG", "后台服务已启动"),
            "restarting": ("WARNING", "后台服务异常，正在重启"),
            "degraded": ("WARNING", "后台服务持续异常，已进入降级状态"),
            "recovered": ("INFO", "后台服务已恢复"),
            "stopping": ("DEBUG", "后台服务正在停止"),
        }
        level, message = health_presentation[event.state.value]
        log_event(
            _LOGGER,
            level,
            "service.health_changed",
            message,
            task=event.task,
            state=event.state.value,
            failure_count=event.failure_count,
            failure_window_seconds=event.failure_window_seconds,
            next_delay_seconds=event.next_delay_seconds,
        )
        if gui_protocol_enabled():
            gui_event(
                "service_health",
                task=event.task,
                state=event.state.value,
                failure_count=event.failure_count,
                failure_window_seconds=event.failure_window_seconds,
                next_delay_seconds=event.next_delay_seconds,
            )

    supervisor = TaskSupervisor(health_callback=publish_health)

    def stop_accepting() -> None:
        try:
            channels.dictation.stop_accepting()
        finally:
            unbind_shortcuts()

    async with ApplicationRuntime(
        supervisor,
        gui=gui_protocol_enabled(),
        stop_accepting=stop_accepting,
    ) as runtime:
        runtime.add_cleanup("asr", close_provider_runtime)
        runtime.add_cleanup("polish", lambda: close_polish_http_client("shutdown"))
        runtime.add_cleanup("recording_worker", shutdown_recording_worker)
        runtime.add_cleanup(
            "vision", lambda: stop_vision_context_service(get_vision_context_task())
        )
        # Local-only provider preparation. Network transport warm-up starts with a
        # recording so application startup remains offline.
        try:
            prepare_provider_runtime()
        except Exception as exc:
            log_exception(
                _LOGGER,
                "WARNING",
                "provider.local_prepare_failed",
                "转录服务本地预备失败，将在首次录音时重试",
                exc,
            )

        # Keep the backend alive when no input is connected; the worker recovers it.
        runtime.add_cleanup("audio", lambda: asyncio.to_thread(stream_close))
        supervisor.start_restartable("default_input", watch_default_input)

        previous_sigint = signal.signal(
            signal.SIGINT, lambda *_args: graceful_shutdown.set()
        )

        async def restore_signal() -> None:
            signal.signal(signal.SIGINT, previous_sigint)

        runtime.add_cleanup("sigint", restore_signal)

        async def run_vision() -> None:
            task = start_vision_context_service()
            if task is None:
                await asyncio.Future()
                return
            try:
                await task
            finally:
                await stop_vision_context_service(task)

        async def run_tsf_service() -> None:
            try:
                if not tsf_bridge.start(loop):
                    raise tsf_bridge.startup_error or RuntimeError(
                        "TSF named-pipe broker failed to start"
                    )
                await tsf_bridge.wait_until_stopped()
            finally:
                tsf_bridge.stop()

        result_consumer = supervisor.start_critical(
            "recv_result", recv_result(channels.dictation, channels.queue_out)
        )
        runtime.set_dictation_shutdown(
            lambda: shutdown_dictation(result_consumer, channels)
        )
        bond_shortcut()
        supervisor.start_restartable(
            "control_request_watcher",
            lambda: watch_control_requests(supervisor, channels),
        )
        supervisor.start_restartable(
            "overlay_level_publisher", lambda: publish_overlay_levels(channels.capture)
        )
        supervisor.start_restartable("reflection_worker", run_reflection_worker)
        supervisor.start_restartable("vision_context", run_vision)
        if gui_protocol_enabled():
            gui_event(
                "logging_session",
                run_id=_logging_session.run_id,
                session_directory=str(_logging_session.session_directory.resolve()),
                current_text_segment=str(_logging_session.current_text_path.resolve()),
                current_jsonl_segment="",
            )
            snapshot_refresh = asyncio.Event()
            supervisor.start_critical(
                "gui_command_loop",
                run_gui_command_loop(channels, graceful_shutdown, snapshot_refresh),
            )
            supervisor.start_restartable(
                "gui_snapshot_publisher",
                lambda: publish_gui_snapshots(
                    channels, logging_session=_logging_session, refresh=snapshot_refresh
                ),
            )
        if tsf_bridge.enabled:
            supervisor.start_restartable("tsf_pipe", run_tsf_service)
        log_event(_LOGGER, "INFO", "service.ready", "CapsWriter 已就绪")

        await _wait_for_shutdown(supervisor, graceful_shutdown)


async def _wait_for_shutdown(
    supervisor: TaskSupervisor, graceful_shutdown: asyncio.Event
) -> None:
    fatal_wait = asyncio.create_task(supervisor.wait_for_fatal(), name="fatal_wait")
    graceful_wait = asyncio.create_task(graceful_shutdown.wait(), name="graceful_wait")
    try:
        done, _pending = await asyncio.wait(
            (fatal_wait, graceful_wait), return_when=asyncio.FIRST_COMPLETED
        )
        if fatal_wait in done:
            failure = fatal_wait.result()
            log_exception(
                _LOGGER,
                "CRITICAL",
                "runtime.critical_task_failed",
                "核心任务发生严重错误，正在关闭服务",
                failure.error,
                task=failure.task,
            )
            raise RuntimeError(
                f"critical task failed: {failure.task}"
            ) from failure.error
    finally:
        for waiter in (fatal_wait, graceful_wait):
            if not waiter.done():
                waiter.cancel()
        await asyncio.gather(fatal_wait, graceful_wait, return_exceptions=True)


def init_mic():
    startup_slot_acquired = False
    try:
        if not sys.argv[1:]:
            startup_slot_acquired = prepare_replacement_startup(
                Path(ROOT_DIR),
                "core_client",
                lambda: terminate_python_script_processes(
                    Path(ROOT_DIR) / "core_client.py", exclude_pid=os.getpid()
                ),
            )
            if not startup_slot_acquired:
                log_event(
                    _LOGGER,
                    "ERROR",
                    "startup.existing_process_active",
                    "无法完成 CapsWriter 后台录音进程替换，本次启动已退出",
                )
                return
        asyncio.run(main_mic())
    except KeyboardInterrupt:
        log_event(_LOGGER, "INFO", "service.interrupted", "CapsWriter 已停止")
    finally:
        try:
            if startup_slot_acquired:
                release_startup_slot(Path(ROOT_DIR), "core_client")
        finally:
            _logging_session.close()


if __name__ == "__main__":
    init_mic()
