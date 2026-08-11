"""Build provider-neutral ASR context from request-time application state."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from src.infra.user_lexicon import load_words
from src.provider.domain import ResolvedModel
from src.provider.provider_settings import get_context_prompt, use_resolved_model
from src.transcribe.contracts import (
    EndpointingOptions,
    HotwordHint,
    RecognitionContext,
    RecognitionOptions,
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)

if TYPE_CHECKING:
    from src.polish.llm_polish import PolishRequestContext


def _language_hints(settings: Mapping[str, Any]) -> tuple[str, ...]:
    raw = settings.get("language_hints")
    if raw is None:
        raw = settings.get("languages")
    if raw is None:
        raw = settings.get("language")
    if raw is None:
        return ()
    values: Iterable[Any]
    if isinstance(raw, str):
        values = raw.split(",")
    elif isinstance(raw, Iterable):
        values = raw
    else:
        values = (raw,)
    return tuple(str(value).strip() for value in values if str(value).strip())


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return None


def build_recognition_context(
    model: ResolvedModel,
    *,
    foreground_text: str | None = None,
    text_items: Iterable[TextContextItem] = (),
    prior_user_transcripts: Iterable[str] = (),
    prior_assistant_replies: Iterable[str] = (),
    captured_at: float | None = None,
) -> RecognitionContext:
    """Capture semantic hints once without choosing provider transport fields."""
    with use_resolved_model(model):
        background = get_context_prompt()

    ordered_items: list[TextContextItem] = []
    if foreground_text and foreground_text.strip():
        ordered_items.append(
            TextContextItem(
                TextContextKind.FOREGROUND_TEXT,
                foreground_text,
                priority=100,
            )
        )
    ordered_items.extend(text_items)
    ordered_items.extend(
        TextContextItem(
            TextContextKind.PRIOR_USER_TRANSCRIPT,
            text,
            priority=50,
        )
        for text in prior_user_transcripts
        if str(text).strip()
    )
    ordered_items.extend(
        TextContextItem(
            TextContextKind.PRIOR_ASSISTANT_REPLY,
            text,
            priority=40,
        )
        for text in prior_assistant_replies
        if str(text).strip()
    )
    kwargs: dict[str, Any] = {}
    if captured_at is not None:
        kwargs["captured_at"] = captured_at
    return RecognitionContext(
        background=background or None,
        text_items=tuple(ordered_items),
        hotwords=tuple(HotwordHint(word) for word in load_words()),
        language_hints=_language_hints(model.settings),
        **kwargs,
    )


def build_recognition_options(model: ResolvedModel) -> RecognitionOptions:
    """Read only canonical cross-provider output controls from model settings."""
    settings = model.settings
    timestamp_value = str(settings.get("timestamps") or "none").strip().lower()
    try:
        timestamps = TimestampGranularity(timestamp_value)
    except ValueError:
        timestamps = TimestampGranularity.NONE

    endpointing_value = settings.get("endpointing")
    endpointing = None
    if isinstance(endpointing_value, Mapping):
        silence_value = endpointing_value.get("silence_ms")
        sensitivity_value = endpointing_value.get("sensitivity")
        try:
            silence_ms = int(silence_value) if silence_value is not None else None
        except (TypeError, ValueError):
            silence_ms = None
        try:
            sensitivity = (
                float(sensitivity_value) if sensitivity_value is not None else None
            )
        except (TypeError, ValueError):
            sensitivity = None
        endpointing = EndpointingOptions(
            enabled=_optional_bool(endpointing_value.get("enabled")),
            silence_ms=silence_ms,
            sensitivity=sensitivity,
            semantic=_optional_bool(endpointing_value.get("semantic")),
        )

    return RecognitionOptions(
        punctuation=_optional_bool(settings.get("punctuation")),
        text_normalization=_optional_bool(settings.get("text_normalization")),
        disfluency_removal=_optional_bool(settings.get("disfluency_removal")),
        timestamps=timestamps,
        diarization=bool(_optional_bool(settings.get("diarization")) or False),
        audio_events=bool(_optional_bool(settings.get("audio_events")) or False),
        endpointing=endpointing,
    )


def enrich_recognition_context(
    base: RecognitionContext,
    captured: PolishRequestContext | None,
) -> RecognitionContext:
    """Merge request-time UI/history capture into an immutable ASR context."""
    if captured is None:
        return base
    items = list(base.text_items)
    textbox = captured.captured_textbox_context
    if textbox is not None and textbox.text.strip():
        items.append(
            TextContextItem(
                TextContextKind.FOREGROUND_TEXT,
                textbox.text,
                priority=100,
            )
        )
    items.extend(
        TextContextItem(
            TextContextKind.PRIOR_USER_TRANSCRIPT,
            text,
            priority=50,
        )
        for text in captured.asr_history
        if text.strip()
    )
    return RecognitionContext(
        background=base.background,
        text_items=tuple(items),
        hotwords=base.hotwords,
        language_hints=base.language_hints,
        captured_at=captured.prepared_at,
    )
