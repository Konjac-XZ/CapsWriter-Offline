from __future__ import annotations


CURRENT_TRANSCRIPTION_MODEL_SLUGS = frozenset(
    {
        "gpt-transcribe",
        "gpt-live-transcribe",
        "gpt-realtime-whisper",
    }
)


def openai_model_slug(model: str) -> str:
    """Return the OpenAI model part of a direct or gateway-qualified ID."""
    return str(model or "").strip().lower().rsplit("/", 1)[-1]


def is_current_transcription_model(model: str) -> bool:
    return openai_model_slug(model) in CURRENT_TRANSCRIPTION_MODEL_SLUGS
