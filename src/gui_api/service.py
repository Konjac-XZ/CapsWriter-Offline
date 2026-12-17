from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, cast

from src.infra.config import config as Config
from src.infra.cosmic import Cosmic
from src.audio.stream import (
    get_active_input_device_name,
    get_input_device_snapshot,
    set_input_device,
)
from src.audio.retry_cache import get_latest_audio_levels
from src.infra.daily_input_stats import get_today_input_usage
from src.infra.finalized_history import load_finalized_history
from src.infra.gui_output import gui_event
from src.infra.runtime_logging import (
    LoggingSession,
    get_runtime_file_log_level,
    get_runtime_gui_log_level,
    get_runtime_log_level,
    log_event,
    set_runtime_file_log_level,
    set_runtime_gui_log_level,
    set_runtime_log_level,
    trace,
)
from src.gui_api.configuration import (
    get_configuration_snapshot,
    update_asr_prompt,
    update_context_setting,
    update_llm_model,
    update_llm_prompt,
)
from src.gui_api.lexicon import update_lexicon_editor_text
from src.gui_api.tsf_versions import (
    inspect_tsf_dll_versions,
    restart_outdated_tsf_hosts,
)
from src.personalization.reflection import (
    get_reflection_status_snapshot,
    request_manual_reflection,
)
from src.personalization.store import (
    RuleConflictEdit,
    clear_personalization_data,
    discard_pending_corrections,
    create_learned_rule,
    delete_learned_rule,
    get_learned_rules_snapshot,
    get_pending_rule_conflicts,
    resolve_rule_conflict,
    save_rule_conflict_edits,
    set_learned_rule_enabled,
    set_learned_rule_reviewed,
    update_learned_rule,
)
from src.pipeline.regex_replace import get_regex_rules, set_regex_rules
from src.polish.session_constraint import (
    read_session_constraint,
    write_session_constraint,
)
from src.provider.domain import InputMode, ModelRef
from src.provider.provider_config import provider_manager
from src.tsf_ipc import get_tsf_speech_tip_bridge


GUI_PROTOCOL_VERSION = 2
COMMAND_MARKER = "CW_COMMAND:"
GUI_PROTOCOL_ENV = "CAPSWRITER_GUI_PROTOCOL"
_LOGGER = logging.getLogger("capswriter.gui_api.service")


def _parse_rule_conflict_edit(value: object) -> RuleConflictEdit:
    if not isinstance(value, dict):
        raise ValueError("conflict rule must be an object")
    value = cast(dict[str, object], value)
    rule_id = value.get("id")
    updated_at = value.get("updated_at")
    preferred = value.get("preferred_value")
    avoid = value.get("avoid_values")
    keywords = value.get("keywords")
    if (
        type(rule_id) is not int
        or rule_id <= 0
        or not isinstance(updated_at, (int, float))
        or isinstance(updated_at, bool)
        or not isinstance(preferred, str)
        or not isinstance(avoid, list)
        or not isinstance(keywords, list)
        or any(not isinstance(item, str) for item in (*avoid, *keywords))
    ):
        raise ValueError("invalid conflict rule fields")
    return RuleConflictEdit(
        id=rule_id,
        updated_at=float(updated_at),
        preferred_value=preferred,
        avoid_values=tuple(cast(list[str], avoid)),
        keywords=tuple(cast(list[str], keywords)),
    )


def gui_protocol_enabled() -> bool:
    return os.getenv(GUI_PROTOCOL_ENV, "").strip() == str(GUI_PROTOCOL_VERSION)


def get_last_request_result() -> str:
    """Return the latest available final text without exposing it in snapshots."""
    live_result = Cosmic.last_request_final_text
    if live_result.strip():
        return live_result
    items = load_finalized_history()
    return items[-1].original_text if items else ""


def _model_snapshot() -> tuple[dict[str, object] | None, list[dict[str, object]]]:
    active = provider_manager.get_active_model()
    active_snapshot: dict[str, object] | None = None
    if active is not None:
        active_snapshot = {
            "provider_id": active.ref.provider_id,
            "model_id": active.ref.model_id,
            "provider_name": active.provider_name,
            "model_name": active.model_name,
            "label": f"{active.model_name} · {active.provider_name}",
            "input_mode": active.input_mode.value,
            "input_modes": sorted(mode.value for mode in active.input_modes),
            "incremental_output": active.incremental_output,
        }
    models: list[dict[str, object]] = []
    for info in provider_manager.list_models():
        ref = info["ref"]
        if not isinstance(ref, ModelRef):
            continue
        models.append(
            {
                "provider_id": ref.provider_id,
                "model_id": ref.model_id,
                "provider_name": str(info["provider_name"]),
                "model_name": str(info["name"]),
                "label": str(info["label"]),
                "input_modes": sorted(mode.value for mode in info["input_modes"]),
                "input_mode": provider_manager.get_model_mode(ref).value,
                "incremental_output": bool(info["incremental_output"]),
                "active": bool(info["active"]),
            }
        )
    return active_snapshot, models


def build_service_snapshot() -> dict[str, object]:
    active_model, models = _model_snapshot()
    bridge = get_tsf_speech_tip_bridge()
    audio_levels = get_latest_audio_levels()
    daily_stats = get_today_input_usage()
    daily_input_count = daily_stats[0] if daily_stats is not None else 0
    daily_audio_duration = daily_stats[1] if daily_stats is not None else None
    return {
        "protocol_version": GUI_PROTOCOL_VERSION,
        "service": {
            "process_id": os.getpid(),
            "recording": bool(Cosmic.on),
            "transcribing": bool(getattr(Cosmic, "transcribe_busy", False)),
            "active_task_id": getattr(Cosmic, "active_task_id", None),
        },
        "active_model": active_model,
        "models": models,
        "input_devices": get_input_device_snapshot(),
        "active_input_device_name": get_active_input_device_name(),
        "daily_input_count": daily_input_count,
        "daily_audio_duration_seconds": daily_audio_duration,
        "daily_submitted_audio_duration_seconds": (
            daily_stats[2] if daily_stats is not None else None
        ),
        "daily_input_density": (
            daily_input_count * 60 / daily_audio_duration
            if daily_audio_duration is not None and daily_audio_duration > 0
            else None
        ),
        "latest_audio_levels": {
            "average_dbfs": audio_levels[0] if audio_levels is not None else None,
            "peak_dbfs": audio_levels[1] if audio_levels is not None else None,
        },
        "latest_request_metrics": dict(Cosmic.last_request_metrics),
        "session_constraint": read_session_constraint(),
        "reflection": get_reflection_status_snapshot(),
        "tsf": bridge.get_status_snapshot(),
    }


async def _dispatch_command(command: str, payload: dict[str, Any]) -> object:
    if command == "shutdown":
        return {"accepted": True}
    if command == "get_snapshot":
        return await asyncio.to_thread(build_service_snapshot)
    if command == "get_last_request_result":
        return {"text": await asyncio.to_thread(get_last_request_result)}
    if command == "get_log_level":
        return {"level": get_runtime_log_level()}
    if command == "set_log_level":
        level = set_runtime_log_level(str(payload.get("level", "")))
        return {"level": level}
    if command == "get_log_levels":
        return {
            "gui_level": get_runtime_gui_log_level(),
            "file_level": get_runtime_file_log_level(),
        }
    if command == "set_gui_log_level":
        level = set_runtime_gui_log_level(str(payload.get("level", "")))
        return {"level": level}
    if command == "set_file_log_level":
        level = set_runtime_file_log_level(str(payload.get("level", "")))
        return {"level": level}
    if command == "set_session_constraint":
        text = str(payload.get("text", ""))
        await asyncio.to_thread(write_session_constraint, text)
        return {"session_constraint": await asyncio.to_thread(read_session_constraint)}
    if command == "get_configuration":
        return await asyncio.to_thread(
            get_configuration_snapshot, request_id=payload.get("request_id")
        )
    if command == "get_regex_rules":
        return await asyncio.to_thread(get_regex_rules)
    if command == "set_regex_rules":
        return await asyncio.to_thread(
            set_regex_rules,
            payload.get("stage"),
            payload.get("rules"),
            expected_rules=payload.get("expected_rules"),
        )
    if command == "set_recording_postprocessing":
        from src.infra.config import save_postprocessing

        settings = {
            key: value
            for key, value in payload.items()
            if key not in {"protocol_version", "request_id", "command"}
        }
        return await asyncio.to_thread(save_postprocessing, settings)
    if command == "set_trim_long_pauses":
        from src.gui_api.configuration import update_trim_long_pauses

        enabled = payload.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        return await asyncio.to_thread(update_trim_long_pauses, enabled)
    if command == "get_polish_history":
        from src.polish.llm_polish import get_finalized_history

        return {"items": await asyncio.to_thread(get_finalized_history)}
    if command == "get_learned_rules":
        return await asyncio.to_thread(
            get_learned_rules_snapshot,
            limit=int(payload.get("limit", 500)),
            offset=int(payload.get("offset", 0)),
            status=str(payload.get("status", "all")),
            review=str(payload.get("review", "all")),
            sort=str(payload.get("sort", "usage_desc")),
            query=str(payload.get("query", "")),
        )
    if command == "start_personalization_learning":
        return request_manual_reflection()
    if command == "discard_pending_corrections":
        return await asyncio.to_thread(discard_pending_corrections)
    if command == "get_rule_conflicts":
        return {"items": await asyncio.to_thread(get_pending_rule_conflicts)}
    if command == "save_rule_conflict_edits":
        rule_id = payload.get("rule_id")
        old_rules = payload.get("old_rules")
        if type(rule_id) is not int or not isinstance(old_rules, list):
            raise ValueError("invalid conflict edit request")
        new_rule = _parse_rule_conflict_edit(payload.get("new_rule"))
        edits = [_parse_rule_conflict_edit(value) for value in old_rules]
        await asyncio.to_thread(save_rule_conflict_edits, rule_id, new_rule, edits)
        return {"saved": rule_id}
    if command == "resolve_rule_conflict":
        rule_id = int(payload.get("rule_id", 0))
        await asyncio.to_thread(
            resolve_rule_conflict, rule_id, str(payload.get("action", ""))
        )
        return {"resolved": rule_id}
    if command == "create_learned_rule":
        avoid_values = payload.get("avoid_values", [])
        keywords = payload.get("keywords", [])
        if not isinstance(avoid_values, list) or not isinstance(keywords, list):
            raise ValueError("avoid_values and keywords must be arrays")
        rule_id = await asyncio.to_thread(
            create_learned_rule,
            preferred_value=str(payload.get("preferred_value", "")),
            avoid_values=avoid_values,
            keywords=keywords,
            status=str(payload.get("status", "")),
        )
        return {"created": rule_id}
    if command == "update_learned_rule":
        avoid_values = payload.get("avoid_values", [])
        keywords = payload.get("keywords", [])
        if not isinstance(avoid_values, list) or not isinstance(keywords, list):
            raise ValueError("avoid_values and keywords must be arrays")
        rule_id = int(payload.get("rule_id", 0))
        await asyncio.to_thread(
            update_learned_rule,
            rule_id=rule_id,
            preferred_value=str(payload.get("preferred_value", "")),
            avoid_values=avoid_values,
            keywords=keywords,
            status=str(payload.get("status", "")),
        )
        return {"updated": rule_id}
    if command == "delete_learned_rule":
        rule_id = int(payload.get("rule_id", 0))
        deleted = await asyncio.to_thread(delete_learned_rule, rule_id)
        if not deleted:
            raise ValueError("learned rule does not exist")
        return {"deleted": rule_id}
    if command == "set_learned_rule_reviewed":
        rule_id = int(payload.get("rule_id", 0))
        reviewed = payload.get("reviewed")
        if not isinstance(reviewed, bool):
            raise ValueError("reviewed must be a boolean")
        await asyncio.to_thread(set_learned_rule_reviewed, rule_id, reviewed)
        return {"updated": rule_id, "user_reviewed": reviewed}
    if command == "set_learned_rule_enabled":
        rule_id = payload.get("rule_id")
        enabled = payload.get("enabled")
        if type(rule_id) is not int or not isinstance(enabled, bool):
            raise ValueError("invalid rule enabled request")
        status = await asyncio.to_thread(set_learned_rule_enabled, rule_id, enabled)
        return {"updated": rule_id, "status": status}
    if command == "clear_personalization":
        return await asyncio.to_thread(clear_personalization_data)
    if command == "inspect_tsf_dll_versions":
        exclude_pid = int(payload.get("exclude_pid", 0))
        return await asyncio.to_thread(
            inspect_tsf_dll_versions,
            exclude_pid=exclude_pid if exclude_pid > 0 else None,
        )
    if command == "restart_outdated_tsf_hosts":
        return await asyncio.to_thread(
            restart_outdated_tsf_hosts,
            exclude_pid=int(payload.get("exclude_pid", 0)),
        )
    if command == "set_asr_prompt":
        return await asyncio.to_thread(
            update_asr_prompt,
            str(payload.get("provider_id", "")),
            str(payload.get("text", "")),
        )
    if command == "set_llm_prompt":
        return await asyncio.to_thread(
            update_llm_prompt,
            str(payload.get("text", "")),
        )
    if command == "set_translation_prompt":
        from src.gui_api.configuration import update_translation_prompt

        return await asyncio.to_thread(
            update_translation_prompt,
            str(payload.get("text", "")),
        )
    if command == "set_llm_model":
        return await asyncio.to_thread(
            update_llm_model,
            str(payload.get("model", "")),
        )
    if command == "set_context_setting":
        name = str(payload.get("name", ""))
        enabled = bool(payload.get("enabled", False))
        trace(
            _LOGGER,
            "GUI context setting command received name=%s enabled=%s",
            name,
            enabled,
        )
        result = await asyncio.to_thread(
            update_context_setting,
            name,
            enabled,
        )
        if name == "vision":
            from src.polish.vision_context import (
                start_vision_context_service,
                stop_vision_context_service,
            )

            vision_task = getattr(Cosmic, "vision_context_task", None)
            if enabled and (vision_task is None or vision_task.done()):
                start_vision_context_service()
            elif not enabled:
                await stop_vision_context_service(vision_task)
        return result
    if command == "set_lexicon":
        return await asyncio.to_thread(
            update_lexicon_editor_text,
            str(payload.get("text", "")),
        )
    if command == "set_active_model":
        ref = ModelRef(
            str(payload.get("provider_id", "")).strip(),
            str(payload.get("model_id", "")).strip(),
        )
        if not ref.provider_id or not ref.model_id:
            raise ValueError("provider_id and model_id are required")
        if not provider_manager.set_active_model(ref):
            raise ValueError(f"unknown transcription model: {ref.key}")
        return {"active_model": ref.key, "apply_mode": "next_recording"}
    if command == "set_input_device":
        devices = await asyncio.to_thread(
            set_input_device, str(payload.get("device_id", ""))
        )
        return {"input_devices": devices, "apply_mode": "immediate"}
    if command == "set_model_mode":
        ref = ModelRef(
            str(payload.get("provider_id", "")).strip(),
            str(payload.get("model_id", "")).strip(),
        )
        mode = InputMode(str(payload.get("mode", "")))
        if not provider_manager.set_model_mode(ref, mode):
            raise ValueError(f"cannot set {ref.key} to {mode.value}")
        return {"model": ref.key, "mode": mode.value, "apply_mode": "next_recording"}
    if command == "reload_providers":
        if Cosmic.on or bool(getattr(Cosmic, "transcribe_busy", False)):
            raise RuntimeError("当前正在录音或识别，不能重载转录配置")
        await asyncio.to_thread(provider_manager.load_providers)
        active, models = await asyncio.to_thread(_model_snapshot)
        return {"active_model": active, "models": models}
    if command == "retry_latest":
        if Cosmic.on or bool(getattr(Cosmic, "transcribe_busy", False)):
            raise RuntimeError("当前正在录音或识别，不能重试最近录音")

        from src.audio.retry_cache import get_latest_recording
        from src.audio.send_audio import retry_latest_audio

        recording = get_latest_recording()
        if recording is None:
            raise RuntimeError("没有可重试的最近录音")
        asyncio.create_task(
            retry_latest_audio(recording), name="native_gui_retry_latest"
        )
        return {"accepted": True}
    if command in {"get_latest_audio", "get_latest_wav"}:
        from src.audio.retry_cache import get_latest_playback_path

        path = get_latest_playback_path()
        return {"path": str(path) if path is not None else None}
    if command == "abandon_current":
        from src.keyboard.shortcut_handler import request_abandon_current_task

        request_abandon_current_task()
        return {"accepted": True, "queued": True}
    if command == "toggle_recording":
        from src.keyboard.shortcut_handler import (
            finish_task,
            launch_task,
            native_record_shortcut_matches,
            queue_recording_action,
        )

        shortcut = str(payload.get("shortcut", ""))
        is_translation = shortcut.strip().casefold() == "f16"
        if (is_translation and not Config.translation_shortcut_enabled) or (
            not native_record_shortcut_matches(shortcut)
        ):
            return {"accepted": False, "recording": bool(Cosmic.on)}

        feedback_id = payload.get("feedback_id")
        feedback_fields = (
            {"feedback_id": feedback_id}
            if isinstance(feedback_id, str) and feedback_id
            else {}
        )

        def toggle() -> None:
            if Cosmic.on:
                finish_task()
            else:
                from src.transcribe.events import RecordingMode

                launch_task(
                    RecordingMode.TRANSLATE if is_translation else RecordingMode.POLISH,
                    **feedback_fields,
                )

        # Acknowledge queue acceptance immediately so the stdin owner can read
        # a following abandon command while Core Audio restoration is slow.
        queue_recording_action(toggle)
        return {"accepted": True, "queued": True}
    if command == "clear_history":
        from src.polish.llm_polish import clear_finalized_history

        cleared = await asyncio.to_thread(clear_finalized_history)
        if cleared is None:
            raise RuntimeError("清除最近上屏消息记录失败")
        return {"cleared": cleared}
    raise ValueError(f"unknown GUI command: {command}")


async def run_gui_command_loop(shutdown_event: asyncio.Event | None = None) -> None:
    if not gui_protocol_enabled():
        return
    gui_event(
        "protocol_hello",
        protocol_version=GUI_PROTOCOL_VERSION,
        process_id=os.getpid(),
        translation_shortcut_enabled=Config.translation_shortcut_enabled,
    )
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[tuple[str, float, str] | None] = asyncio.Queue()

    def read_stdin() -> None:
        try:
            for line in sys.stdin:
                # Capture receipt before scheduling on the event loop, without
                # writing logs from the stdin reader or contending for stdout.
                received = (
                    line,
                    time.perf_counter(),
                    datetime.now(timezone.utc).isoformat(),
                )
                loop.call_soon_threadsafe(lines.put_nowait, received)
        finally:
            loop.call_soon_threadsafe(lines.put_nowait, None)

    threading.Thread(
        target=read_stdin,
        name="native_gui_stdin_reader",
        daemon=True,
    ).start()
    while True:
        received = await lines.get()
        if received is None:
            raise RuntimeError("WinUI owner channel closed without graceful shutdown")
        line, received_at, received_utc = received
        # Protocol v2 is UTF-8 without BOM. Tolerate a BOM on the first
        # redirected stdin line so one malformed client write cannot hang.
        line = line.lstrip("\ufeff").strip()
        if not line.startswith(COMMAND_MARKER):
            continue
        request_id: object = None
        command = ""
        try:
            payload = json.loads(line[len(COMMAND_MARKER) :])
            if not isinstance(payload, dict):
                raise ValueError("command payload must be an object")
            request_id = payload.get("request_id")
            if payload.get("protocol_version") != GUI_PROTOCOL_VERSION:
                raise ValueError(
                    f"unsupported GUI protocol version: {payload.get('protocol_version')}"
                )
            command = str(payload.get("command", ""))
            command_started = time.perf_counter()
            log_event(
                _LOGGER,
                logging.DEBUG if command == "get_configuration" else "TRACE",
                "gui.command_started",
                "开始处理 GUI 命令",
                forward_to_gui=False,
                request_id=request_id,
                command=command,
                stdin_received_at=received_utc,
                queue_wait_ms=round((command_started - received_at) * 1000, 3),
                queued_commands=lines.qsize(),
            )
            dispatch_started = time.perf_counter()
            result = await _dispatch_command(command, payload)
            dispatch_finished = time.perf_counter()
            dispatch_ms = (dispatch_finished - dispatch_started) * 1000
            start_log_ms = (dispatch_started - command_started) * 1000
            log_event(
                _LOGGER,
                logging.DEBUG
                if command == "get_configuration" or start_log_ms + dispatch_ms >= 1000
                else "TRACE",
                "gui.command_finished",
                "GUI 命令处理完成",
                forward_to_gui=False,
                request_id=request_id,
                command=command,
                start_log_ms=round(start_log_ms, 3),
                dispatch_ms=round(dispatch_ms, 3),
            )
            gui_event(
                "command_result",
                protocol_version=GUI_PROTOCOL_VERSION,
                request_id=request_id,
                command=command,
                ok=True,
                result=result,
            )
            log_event(
                _LOGGER,
                logging.DEBUG if command == "get_configuration" else "TRACE",
                "gui.command_response_emitted",
                "GUI 命令结果写入结束",
                forward_to_gui=False,
                request_id=request_id,
                command=command,
                response_write_ms=round(
                    (time.perf_counter() - dispatch_finished) * 1000, 3
                ),
                total_ms=round((time.perf_counter() - received_at) * 1000, 3),
            )
            if command == "shutdown":
                if shutdown_event is None:
                    return
                shutdown_event.set()
                await asyncio.Future()
        except Exception as exc:  # noqa: BLE001 - report command failures to the GUI
            log_event(
                _LOGGER,
                logging.DEBUG if command == "get_configuration" else "TRACE",
                "gui.command_failed",
                "GUI 命令处理失败",
                forward_to_gui=False,
                request_id=request_id,
                command=command,
                total_ms=round((time.perf_counter() - received_at) * 1000, 3),
                error_type=type(exc).__name__,
            )
            gui_event(
                "command_result",
                protocol_version=GUI_PROTOCOL_VERSION,
                request_id=request_id,
                ok=False,
                error={"type": type(exc).__name__, "message": str(exc)},
            )


async def publish_gui_snapshots(
    interval_seconds: float = 1.0, *, logging_session: LoggingSession | None = None
) -> None:
    if not gui_protocol_enabled():
        return
    previous: dict[str, object] | None = None
    previous_health: dict[str, str] | None = None
    while True:
        if logging_session is not None:
            health = {
                name: status.state for name, status in logging_session.health.items()
            }
            if health != previous_health:
                gui_event("logging_health", channels=health)
                previous_health = health
        try:
            snapshot = await asyncio.to_thread(build_service_snapshot)
            if snapshot != previous:
                gui_event("service_snapshot", snapshot=snapshot)
                previous = snapshot
        except Exception as exc:  # noqa: BLE001 - diagnostics must not stop the client
            gui_event(
                "service_snapshot_error",
                error_type=type(exc).__name__,
                message=str(exc),
            )
        await asyncio.sleep(max(0.25, float(interval_seconds)))
