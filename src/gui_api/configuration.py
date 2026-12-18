from __future__ import annotations

import logging
import time

from src.infra.runtime_logging import log_event, trace
from src.infra.config import postprocessing_snapshot, save_trim_long_pauses
from src.polish.context_settings import (
    get_active_textbox_state_enabled,
    get_history_context_enabled,
    get_textbox_context_enabled,
    get_vscode_workspace_context_enabled,
    set_active_textbox_state_enabled,
    set_history_context_enabled,
    set_textbox_context_enabled,
    set_vscode_workspace_context_enabled,
)
from src.polish.llm_polish import (
    get_polish_model_name,
    get_polish_prompt_text,
    get_translation_model_name,
    get_translation_prompt_text,
    is_llm_polish_enabled,
    update_polish_model_name,
    update_polish_prompt_text,
    update_translation_model_name,
    update_translation_prompt_text,
)
from src.polish.vision_context import (
    is_vision_context_enabled,
    set_vision_context_enabled,
)
from src.provider.provider_config import provider_manager

from .lexicon import get_lexicon_editor_snapshot


_LOGGER = logging.getLogger("capswriter.gui_api.configuration")


def get_configuration_snapshot(*, request_id: str | None = None) -> dict[str, object]:
    started = time.perf_counter()
    log_event(
        _LOGGER,
        logging.DEBUG,
        "configuration.snapshot_started",
        "开始读取配置快照",
        forward_to_gui=False,
        request_id=request_id,
    )
    succeeded = False
    try:
        snapshot = _read_configuration_snapshot()
        succeeded = True
        return snapshot
    finally:
        log_event(
            _LOGGER,
            logging.DEBUG,
            "configuration.snapshot_finished",
            "配置快照读取结束",
            forward_to_gui=False,
            request_id=request_id,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            succeeded=succeeded,
        )


def _read_configuration_snapshot() -> dict[str, object]:
    active = provider_manager.get_active_model()
    provider_id = active.ref.provider_id if active is not None else None
    return {
        "provider_id": provider_id,
        "provider_name": active.provider_name if active is not None else None,
        "asr_prompt": provider_manager.get_provider_prompt() if active else "",
        "llm_prompt": get_polish_prompt_text(),
        "translation_prompt": get_translation_prompt_text(),
        "llm_model": get_polish_model_name(),
        "translation_model": get_translation_model_name(),
        "llm_enabled": is_llm_polish_enabled(),
        **postprocessing_snapshot(),
        "history_context_enabled": get_history_context_enabled(default=False),
        "textbox_context_enabled": get_textbox_context_enabled(default=False),
        "active_textbox_state_enabled": get_active_textbox_state_enabled(default=False),
        "vscode_workspace_context_enabled": get_vscode_workspace_context_enabled(),
        "vision_context_enabled": is_vision_context_enabled(),
        **get_lexicon_editor_snapshot(),
    }


def update_trim_long_pauses(enabled: bool) -> dict[str, object]:
    confirmed = save_trim_long_pauses(enabled)
    return {"enabled": confirmed, "apply_mode": "next_recording"}


def update_asr_prompt(provider_id: str, text: str) -> dict[str, object]:
    provider_id = provider_id.strip()
    if not provider_id:
        raise ValueError("provider_id is required")
    if not provider_manager.update_provider_prompt(
        provider_id,
        prompt=text if text.strip() else None,
    ):
        raise OSError("failed to persist the ASR prompt")
    return {
        "provider_id": provider_id,
        "asr_prompt": (
            provider_manager.get_provider_prompt()
            if provider_id == provider_manager.active_provider
            else text
        ),
        "apply_mode": "next_recording",
    }


def update_llm_prompt(text: str) -> dict[str, object]:
    if not update_polish_prompt_text(text):
        raise OSError("failed to persist the LLM prompt")
    return {"apply_mode": "immediate"}


def update_translation_prompt(text: str) -> dict[str, object]:
    if not update_translation_prompt_text(text):
        raise OSError("failed to persist the translation prompt")
    return {"apply_mode": "immediate"}


def update_llm_model(model: str) -> dict[str, object]:
    requested = model.strip()
    if not requested:
        raise ValueError("model is required")
    if not update_polish_model_name(requested):
        raise OSError("failed to persist the LLM model")
    confirmed = get_polish_model_name()
    if confirmed != requested:
        raise OSError("LLM model readback mismatch")
    return {"model": confirmed, "apply_mode": "immediate"}


def update_translation_model(model: str) -> dict[str, object]:
    requested = model.strip()
    if not update_translation_model_name(requested):
        raise OSError("failed to persist the translation model")
    confirmed = get_translation_model_name()
    if confirmed != requested:
        raise OSError("translation model readback mismatch")
    return {"model": confirmed, "apply_mode": "immediate"}


def update_context_setting(name: str, enabled: bool) -> dict[str, object]:
    settings = {
        "history": (
            set_history_context_enabled,
            lambda: get_history_context_enabled(default=False),
        ),
        "textbox": (
            set_textbox_context_enabled,
            lambda: get_textbox_context_enabled(default=False),
        ),
        "textbox_state": (
            set_active_textbox_state_enabled,
            lambda: get_active_textbox_state_enabled(default=False),
        ),
        "vscode_workspace": (
            set_vscode_workspace_context_enabled,
            get_vscode_workspace_context_enabled,
        ),
        "vision": (set_vision_context_enabled, is_vision_context_enabled),
    }
    setting = settings.get(name)
    if setting is None:
        _LOGGER.warning("上下文设置被拒绝 name=%s reason=unsupported", name)
        raise ValueError(f"unsupported context setting: {name}")
    setter, getter = setting
    trace(
        _LOGGER,
        "Context setting update requested name=%s enabled=%s",
        name,
        enabled,
    )
    if not setter(enabled):
        _LOGGER.error(
            "上下文设置更新失败 name=%s enabled=%s stage=write",
            name,
            enabled,
        )
        raise OSError(f"failed to persist context setting: {name}")
    persisted = bool(getter())
    if persisted != enabled:
        _LOGGER.error(
            "上下文设置更新后校验失败 name=%s requested=%s persisted=%s stage=readback",
            name,
            enabled,
            persisted,
        )
        raise OSError(f"context setting readback mismatch: {name}")
    _LOGGER.debug(
        "上下文设置已确认：name=%s enabled=%s",
        name,
        persisted,
    )
    return {"name": name, "enabled": persisted, "apply_mode": "immediate"}
