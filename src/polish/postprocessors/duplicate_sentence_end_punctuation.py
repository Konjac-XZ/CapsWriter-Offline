from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.polish.postprocessors.contracts import PolishPostprocessContext
from src.polish.textbox_context import TextBoxContext


SENTENCE_END_PUNCTUATION = "。！？!?…｡．"


class DuplicateSentenceEndPunctuationPostprocessor:
    name = "duplicate_sentence_end_punctuation"

    def is_enabled(self, config: Mapping[str, Any]) -> bool:
        return bool(config.get("enabled", True))

    def process(self, text: str, context: PolishPostprocessContext) -> str:
        captured = context.textbox_context
        if not _has_sentence_end_punctuation_after_insertion(captured):
            return text
        return text.rstrip(SENTENCE_END_PUNCTUATION)


def _has_sentence_end_punctuation_after_insertion(
    captured: TextBoxContext | None,
) -> bool:
    if captured is None or not captured.text:
        return False

    if captured.selection_start is not None and captured.selection_end is not None:
        insertion_end = max(captured.selection_start, captured.selection_end)
    elif captured.caret_offset is not None:
        insertion_end = captured.caret_offset
    else:
        return False

    return (
        0 <= insertion_end < len(captured.text)
        and captured.text[insertion_end] in SENTENCE_END_PUNCTUATION
    )


DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR = (
    DuplicateSentenceEndPunctuationPostprocessor()
)
