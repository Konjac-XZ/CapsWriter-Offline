"""Model-specific LiteLLM request behavior supplied by polish configuration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from src.polish.providers.base import PolishCompletionRequest


def get_model_profile(options: Mapping[str, Any], model: str) -> Mapping[str, Any]:
    profiles = options.get("model_profiles", {})
    if not isinstance(profiles, Mapping):
        raise ValueError("litellm.model_profiles must be a mapping")
    profile = profiles.get(model, {})
    if not isinstance(profile, Mapping):
        raise ValueError(f"litellm.model_profiles[{model!r}] must be a mapping")
    return profile


def apply_model_request_profile(
    request: PolishCompletionRequest,
    options: Mapping[str, Any],
    phase: Literal["foreground", "reflection"],
) -> PolishCompletionRequest:
    profile = get_model_profile(options, request.model)
    overrides = profile.get(phase, {})
    if not isinstance(overrides, Mapping):
        raise ValueError(f"Model profile {request.model!r} {phase} must be a mapping")
    allowed = {"reasoning_effort", "thinking", "extra_body"}
    unknown = set(overrides) - allowed
    if unknown:
        raise ValueError(f"Unsupported model profile fields: {sorted(unknown)}")
    values: dict[str, Any] = {}
    for key in allowed & overrides.keys():
        value = overrides[key]
        if key in {"thinking", "extra_body"}:
            if value is not None and not isinstance(value, Mapping):
                raise ValueError(f"Model profile {key} must be a mapping or null")
            if key == "extra_body" and value is not None:
                value = {**(request.extra_body or {}), **value}
        elif value is not None and not isinstance(value, str):
            raise ValueError("Model profile reasoning_effort must be a string or null")
        values[key] = value
    return replace(request, **values)


def thinking_location(options: Mapping[str, Any], model: str) -> str:
    profile = get_model_profile(options, model)
    location = profile.get("thinking_location", "top_level")
    if location not in {"top_level", "extra_body", "omit"}:
        raise ValueError(f"Invalid thinking_location for {model!r}: {location!r}")
    return str(location)
