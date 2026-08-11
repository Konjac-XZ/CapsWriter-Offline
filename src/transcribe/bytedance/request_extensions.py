"""Consume prepared ByteDance backend projections at the transport seam."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.transcribe.contracts import PreparedRequestExtensions


def projection_delta(
    extensions: PreparedRequestExtensions | None,
    *,
    profile_id: str,
) -> dict[str, Any]:
    if extensions is None:
        return {}
    fallback: Mapping[str, Any] | None = None
    for projection in extensions.backend_projections:
        if projection.target.profile_id == profile_id:
            return dict(projection.payload)
        if projection.target.profile_id == "bytedance":
            fallback = projection.payload
    return dict(fallback or {})


def merge_projection_delta(
    payload: dict[str, Any],
    extensions: PreparedRequestExtensions | None,
    *,
    profile_id: str,
) -> dict[str, Any]:
    """Deep-merge the typed ``audio`` and ``request`` projection sections."""

    delta = projection_delta(extensions, profile_id=profile_id)
    for section_name in ("audio", "request"):
        section_delta = delta.get(section_name)
        if not isinstance(section_delta, Mapping):
            continue
        section = payload.setdefault(section_name, {})
        if not isinstance(section, dict):
            continue
        for key, value in section_delta.items():
            if isinstance(value, Mapping) and isinstance(section.get(key), dict):
                section[key].update(value)
            else:
                section[key] = value
    return payload


__all__ = ["merge_projection_delta", "projection_delta"]
