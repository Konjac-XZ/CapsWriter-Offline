from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from src.polish.active_textbox_state import ActiveTextBoxState
from src.polish.textbox_context import TextBoxContext


@dataclass(frozen=True, slots=True)
class PolishPostprocessContext:
    """Non-secret context exposed to final-text postprocessors."""

    source_text: str
    textbox_context: TextBoxContext | None
    active_textbox_state: ActiveTextBoxState | None


class PolishPostprocessor(Protocol):
    """Contract implemented by one synchronous final-text postprocessor."""

    name: str

    def is_enabled(self, config: Mapping[str, Any]) -> bool:
        """Check the processor's own config section, without global config access."""

        ...

    def process(self, text: str, context: PolishPostprocessContext) -> str: ...
