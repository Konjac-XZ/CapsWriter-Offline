from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from src.infra.runtime_logging import log_event
from src.polish.postprocessors.contracts import PolishPostprocessContext


_LOGGER = logging.getLogger("capswriter.polish.postprocessors")
# The native TIP returns at most this many UTF-16 units before the selection.
_TSF_PREFIX_LIMIT = 4096


class DuplicateCurrentLinePrefixPostprocessor:
    name = "duplicate_current_line_prefix"

    def is_enabled(self, config: Mapping[str, Any]) -> bool:
        return bool(config.get("enabled", True))

    def process(self, text: str, context: PolishPostprocessContext) -> str:
        captured = context.textbox_context
        # TSF snapshots exclude our live composition and restore the original
        # selection. UIA can include the current ASR/polish composition, so its
        # otherwise valid caret alone is insufficient evidence for deletion.
        if captured is None or captured.source != "tsf":
            return text
        caret = captured.caret_offset
        if caret is None or not 0 <= caret <= len(captured.text):
            return text
        if captured.selection_start != caret or captured.selection_end != caret:
            return text
        # Only append-at-line-end is safe: never remove a line that will be
        # replaced or whose trailing content would remain after insertion.
        if caret < len(captured.text) and captured.text[caret] not in "\r\n":
            return text
        before = captured.text[:caret]
        line_start = max(before.rfind("\n"), before.rfind("\r")) + 1
        if (
            line_start == 0
            and len(before.encode("utf-16-le")) // 2 >= _TSF_PREFIX_LIMIT
        ):
            return text  # The capture may begin partway through this line.
        line = before[line_start:]
        if not line.strip():
            return text
        # Prefer the complete line, then ignore indentation, and finally allow
        # the returned text to omit whitespace at the end of the captured line.
        prefix = next(
            (
                candidate
                for candidate in (line, line.lstrip(), line.strip())
                if candidate and text.startswith(candidate)
            ),
            None,
        )
        if prefix is None:
            return text
        remaining = text[len(prefix) :]
        if not remaining.strip():
            return text  # Require a strict prefix with meaningful text left.
        log_event(
            _LOGGER,
            "INFO",
            "polish.duplicate_current_line_prefix_removed",
            f"润色结果已移除重复的当前行前缀：{prefix!r}",
            prefix=prefix,
            original_text=text,
            filtered_text=remaining,
            source=captured.source,
        )
        return remaining


DUPLICATE_CURRENT_LINE_PREFIX_POSTPROCESSOR = DuplicateCurrentLinePrefixPostprocessor()
