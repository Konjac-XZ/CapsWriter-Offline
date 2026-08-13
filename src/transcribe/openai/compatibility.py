"""Short-lived compatibility behaviors for non-standard OpenAI gateways.

These behaviors are deliberately opt-in and centralized so they can be removed
without changing the normal OpenAI HTTP or Realtime protocol paths.
"""

from __future__ import annotations

from typing import Any

from src.provider.provider_settings import get_str as ps_get_str
from src.transcribe.openai.model_names import openai_model_slug


OAIPRO_GPT_TRANSCRIBE_BRIDGE_V1 = "oaipro_gpt_transcribe_bridge_v1"


def active_behavior() -> str | None:
    value = ps_get_str(
        "openai_compatibility_behavior",
        env="OPENAI_COMPATIBILITY_BEHAVIOR",
        default=None,
    )
    return value.strip().lower() if value else None


def uses_oaipro_gpt_transcribe_bridge(model: str) -> bool:
    return (
        active_behavior() == OAIPRO_GPT_TRANSCRIBE_BRIDGE_V1
        and openai_model_slug(model) == "gpt-transcribe"
    )


def adjust_transcription_form(form: dict[str, Any]) -> dict[str, Any]:
    """Apply the temporary oaipro HTTP response-format workaround."""
    adjusted = dict(form)
    model = str(adjusted.get("model") or "")
    if uses_oaipro_gpt_transcribe_bridge(model):
        adjusted["response_format"] = "json"
    return adjusted


def realtime_route_model(session_model: str) -> str:
    """Return the temporary oaipro route model for a GPT Transcribe session."""
    if uses_oaipro_gpt_transcribe_bridge(session_model):
        return "gpt-live-transcribe"
    return session_model


def realtime_delay(session_model: str, configured_delay: str | None) -> str | None:
    """Suppress the Live-only delay field for the bridged session model."""
    if uses_oaipro_gpt_transcribe_bridge(session_model):
        return None
    return configured_delay
