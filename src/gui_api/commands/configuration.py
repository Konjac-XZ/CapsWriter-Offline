from __future__ import annotations

import asyncio
import logging

from src.gui_api.configuration import (
    get_configuration_snapshot,
    update_asr_prompt,
    update_context_setting,
    update_llm_model,
    update_llm_prompt,
    update_translation_model,
)
from src.gui_api.lexicon import update_lexicon_editor_text
from src.gui_api.protocol import Payload
from src.infra.runtime_logging import trace
from src.pipeline.channels import DictationChannels
from src.pipeline.regex_replace import get_regex_rules, set_regex_rules
from src.polish.session_constraint import (
    read_session_constraint,
    write_session_constraint,
)

_LOGGER = logging.getLogger("capswriter.gui_api.service")


async def handle_set_session_constraint(
    _channels: DictationChannels, payload: Payload
) -> object:
    text = str(payload.get("text", ""))
    await asyncio.to_thread(write_session_constraint, text)
    return {"session_constraint": await asyncio.to_thread(read_session_constraint)}


async def handle_get_configuration(
    _channels: DictationChannels, payload: Payload
) -> object:
    return await asyncio.to_thread(
        get_configuration_snapshot, request_id=payload.get("request_id")
    )


async def handle_get_regex_rules(
    _channels: DictationChannels, _payload: Payload
) -> object:
    return await asyncio.to_thread(get_regex_rules)


async def handle_set_regex_rules(
    _channels: DictationChannels, payload: Payload
) -> object:
    return await asyncio.to_thread(
        set_regex_rules,
        payload.get("stage"),
        payload.get("rules"),
        expected_rules=payload.get("expected_rules"),
    )


async def handle_set_recording_postprocessing(
    _channels: DictationChannels, payload: Payload
) -> object:
    from src.infra.config import save_postprocessing

    settings = {
        key: value
        for key, value in payload.items()
        if key not in {"protocol_version", "request_id", "command"}
    }
    return await asyncio.to_thread(save_postprocessing, settings)


async def handle_set_trim_long_pauses(
    _channels: DictationChannels, payload: Payload
) -> object:
    from src.gui_api.configuration import update_trim_long_pauses

    enabled = payload.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    return await asyncio.to_thread(update_trim_long_pauses, enabled)


async def handle_set_asr_prompt(
    _channels: DictationChannels, payload: Payload
) -> object:
    return await asyncio.to_thread(
        update_asr_prompt,
        str(payload.get("provider_id", "")),
        str(payload.get("text", "")),
    )


async def handle_set_llm_prompt(
    _channels: DictationChannels, payload: Payload
) -> object:
    return await asyncio.to_thread(
        update_llm_prompt,
        str(payload.get("text", "")),
    )


async def handle_set_translation_prompt(
    _channels: DictationChannels, payload: Payload
) -> object:
    from src.gui_api.configuration import update_translation_prompt

    return await asyncio.to_thread(
        update_translation_prompt,
        str(payload.get("text", "")),
    )


async def handle_set_llm_model(
    _channels: DictationChannels, payload: Payload
) -> object:
    return await asyncio.to_thread(
        update_llm_model,
        str(payload.get("model", "")),
    )


async def handle_set_translation_model(
    _channels: DictationChannels, payload: Payload
) -> object:
    model = payload.get("model")
    if not isinstance(model, str):
        raise ValueError("model must be a string")
    return await asyncio.to_thread(update_translation_model, model)


async def handle_set_context_setting(
    _channels: DictationChannels, payload: Payload
) -> object:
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
            get_vision_context_task,
            start_vision_context_service,
            stop_vision_context_service,
        )

        vision_task = get_vision_context_task()
        if enabled and (vision_task is None or vision_task.done()):
            start_vision_context_service()
        elif not enabled:
            await stop_vision_context_service(vision_task)
    return result


async def handle_set_lexicon(_channels: DictationChannels, payload: Payload) -> object:
    revision = payload.get("expected_revision")
    if not isinstance(revision, str):
        raise ValueError("未读取用户词库，请重新加载")
    return await asyncio.to_thread(
        update_lexicon_editor_text,
        str(payload.get("text", "")),
        expected_revision=revision,
    )
