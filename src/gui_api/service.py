from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone

from src.gui_api.commands import COMMANDS, runtime
from src.gui_api.protocol import (
    COMMAND_MARKER,
    GUI_PROTOCOL_ENV,
    GUI_PROTOCOL_VERSION,
    Payload,
)
from src.infra.config import config as Config
from src.infra.gui_output import gui_event
from src.infra.runtime_logging import LoggingSession, log_event
from src.pipeline.channels import DictationChannels

_LOGGER = logging.getLogger("capswriter.gui_api.service")


def gui_protocol_enabled() -> bool:
    return os.getenv(GUI_PROTOCOL_ENV, "").strip() == str(GUI_PROTOCOL_VERSION)


async def _dispatch_command(
    channels: DictationChannels, command: str, payload: Payload
) -> object:
    handler = COMMANDS.get(command)
    if handler is None:
        raise ValueError(f"unknown GUI command: {command}")
    return await handler(channels, payload)


async def run_gui_command_loop(
    channels: DictationChannels,
    shutdown_event: asyncio.Event | None = None,
    snapshot_refresh: asyncio.Event | None = None,
) -> None:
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
            if command == "toggle_recording":
                # Older GUI versions do not timestamp the hotkey. At least
                # include their wait behind earlier commands in the deadline.
                payload.setdefault("observed_monotonic_ms", received_at * 1000)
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
            result = await _dispatch_command(channels, command, payload)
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
            if snapshot_refresh is not None and command in {
                "set_input_device",
                "set_active_model",
                "set_model_mode",
                "set_session_constraint",
                "reload_providers",
            }:
                snapshot_refresh.set()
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
    channels: DictationChannels,
    interval_seconds: float = 1.0,
    *,
    logging_session: LoggingSession | None = None,
    refresh: asyncio.Event | None = None,
) -> None:
    if not gui_protocol_enabled():
        return
    previous: dict[str, object] | None = None
    previous_health: dict[str, str] | None = None
    if refresh is None:
        refresh = asyncio.Event()
    while True:
        # A rapid A -> B -> A may look unchanged between polls. Publish the
        # authoritative state even then, without blocking the stdin owner.
        force = refresh.is_set()
        refresh.clear()
        if logging_session is not None:
            health = {
                name: status.state for name, status in logging_session.health.items()
            }
            if health != previous_health:
                gui_event("logging_health", channels=health)
                previous_health = health
        try:
            snapshot = await asyncio.to_thread(runtime.build_service_snapshot, channels)
            if refresh.is_set():
                # A command finished during the read. Rebuild before publishing.
                continue
            if force or snapshot != previous:
                gui_event("service_snapshot", snapshot=snapshot)
                previous = snapshot
        except Exception as exc:  # noqa: BLE001 - diagnostics must not stop the client
            previous = None
            gui_event(
                "service_snapshot_error",
                error_type=type(exc).__name__,
                message=str(exc),
            )
        try:
            await asyncio.wait_for(refresh.wait(), max(0.25, float(interval_seconds)))
        except TimeoutError:
            pass
