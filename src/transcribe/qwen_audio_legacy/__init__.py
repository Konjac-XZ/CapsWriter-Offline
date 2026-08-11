"""Qwen Audio Legacy transcription provider package."""

from __future__ import annotations

from typing import Any, Mapping

from src.transcribe.contracts import PreparedRequestExtensions


def projection_payload(
    extensions: PreparedRequestExtensions,
    profile_id: str = "qwen-audio-legacy",
) -> Mapping[str, Any]:
    """Return this transport's prepared payload, failing closed when absent."""
    for projection in extensions.backend_projections:
        if projection.target.profile_id == profile_id:
            return projection.payload
    return {}
