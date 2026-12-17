from __future__ import annotations

import asyncio

from src.gui_api.protocol import Payload
from src.gui_api.tsf_versions import (
    inspect_tsf_dll_versions,
    restart_outdated_tsf_hosts,
)
from src.infra.runtime_logging import (
    get_runtime_file_log_level,
    get_runtime_gui_log_level,
    get_runtime_log_level,
    set_runtime_file_log_level,
    set_runtime_gui_log_level,
    set_runtime_log_level,
)
from src.pipeline.channels import DictationChannels


async def handle_get_log_level(
    _channels: DictationChannels, _payload: Payload
) -> object:
    return {"level": get_runtime_log_level()}


async def handle_set_log_level(
    _channels: DictationChannels, payload: Payload
) -> object:
    level = set_runtime_log_level(str(payload.get("level", "")))
    return {"level": level}


async def handle_get_log_levels(
    _channels: DictationChannels, _payload: Payload
) -> object:
    return {
        "gui_level": get_runtime_gui_log_level(),
        "file_level": get_runtime_file_log_level(),
    }


async def handle_set_gui_log_level(
    _channels: DictationChannels, payload: Payload
) -> object:
    level = set_runtime_gui_log_level(str(payload.get("level", "")))
    return {"level": level}


async def handle_set_file_log_level(
    _channels: DictationChannels, payload: Payload
) -> object:
    level = set_runtime_file_log_level(str(payload.get("level", "")))
    return {"level": level}


async def handle_inspect_tsf_dll_versions(
    _channels: DictationChannels, payload: Payload
) -> object:
    exclude_pid = int(payload.get("exclude_pid", 0))
    return await asyncio.to_thread(
        inspect_tsf_dll_versions,
        exclude_pid=exclude_pid if exclude_pid > 0 else None,
    )


async def handle_restart_outdated_tsf_hosts(
    _channels: DictationChannels, payload: Payload
) -> object:
    return await asyncio.to_thread(
        restart_outdated_tsf_hosts,
        exclude_pid=int(payload.get("exclude_pid", 0)),
    )
