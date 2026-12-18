from __future__ import annotations

import asyncio

from src.gui_api.protocol import Payload
from src.pipeline.channels import DictationChannels
from src.provider.domain import InputMode, ModelRef
from src.provider.provider_config import provider_manager


def model_snapshot() -> tuple[dict[str, object] | None, list[dict[str, object]]]:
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
            "final_redecode": provider_manager.get_model_final_redecode(active.ref),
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
                "final_redecode": provider_manager.get_model_final_redecode(ref),
                "active": bool(info["active"]),
            }
        )
    return active_snapshot, models


def _model_ref(payload: Payload) -> ModelRef:
    return ModelRef(
        str(payload.get("provider_id", "")).strip(),
        str(payload.get("model_id", "")).strip(),
    )


async def handle_set_active_model(
    _channels: DictationChannels, payload: Payload
) -> object:
    ref = _model_ref(payload)
    if not ref.provider_id or not ref.model_id:
        raise ValueError("provider_id and model_id are required")
    if not provider_manager.set_active_model(ref):
        raise ValueError(f"unknown transcription model: {ref.key}")
    return {"active_model": ref.key, "apply_mode": "next_recording"}


async def handle_set_model_mode(
    _channels: DictationChannels, payload: Payload
) -> object:
    ref = _model_ref(payload)
    mode = InputMode(str(payload.get("mode", "")))
    final_redecode = payload.get("final_redecode")
    if "final_redecode" in payload and not isinstance(final_redecode, bool):
        raise ValueError("final_redecode must be a boolean")
    if not provider_manager.set_model_mode(ref, mode, final_redecode=final_redecode):
        raise ValueError(f"cannot set {ref.key} to {mode.value}")
    return {"model": ref.key, "mode": mode.value, "apply_mode": "next_recording"}


async def handle_reload_providers(
    channels: DictationChannels, _payload: Payload
) -> object:
    if channels.capture.active or channels.dictation.busy:
        raise RuntimeError("当前正在录音或识别，不能重载转录配置")
    await asyncio.to_thread(provider_manager.load_providers)
    active, models = await asyncio.to_thread(model_snapshot)
    return {"active_model": active, "models": models}
