"""Render captured textbox state without reading configuration or accessing controls."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from src.polish.postprocessors.duplicate_sentence_end_punctuation import (
    SENTENCE_END_PUNCTUATION,
)

if TYPE_CHECKING:
    from src.polish.active_textbox_state import ActiveTextBoxState
    from src.polish.textbox_context import TextBoxContext

_DEFAULT_TRUNCATE_MARKER = "\n\n[... 中间内容已截断 ...]\n\n"


def _truncate_textbox_context(
    text: str,
    max_chars: int,
    max_tokens: int | None = None,
    *,
    tc_cfg: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    return _truncate_with_token_budget(
        max_chars,
        max_tokens,
        lambda budget: _truncate_textbox_context_by_chars(text, budget, tc_cfg),
    )


def _truncate_textbox_context_by_chars(
    text: str, max_chars: int, tc_cfg: Mapping[str, Any] | None
) -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False

    tc_cfg = tc_cfg or {}
    marker: str = tc_cfg.get("truncate_marker", _DEFAULT_TRUNCATE_MARKER)
    if max_chars <= len(marker) + 32:
        return text[:max_chars], True

    head = max_chars // 3
    tail = max_chars - head - len(marker)
    if tail <= 0:
        return text[:max_chars], True
    return text[:head] + marker + text[-tail:], True


def _format_textbox_context(
    captured: TextBoxContext,
    max_chars: int,
    max_tokens: int | None = None,
    *,
    tc_cfg: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    text = captured.text
    if not _has_usable_caret_offset(captured):
        return _truncate_textbox_context(text, max_chars, max_tokens, tc_cfg=tc_cfg)

    tc_cfg = tc_cfg or {}
    caret_marker = _get_nonempty_string(tc_cfg.get("caret_marker"), "<|caret|>")
    selection_markers = tc_cfg.get("selection_markers")
    selection_start_marker = "<|selection_start|>"
    selection_end_marker = "<|selection_end|>"
    if (
        isinstance(selection_markers, list)
        and len(selection_markers) >= 2
        and isinstance(selection_markers[0], str)
        and isinstance(selection_markers[1], str)
        and selection_markers[0]
        and selection_markers[1]
    ):
        selection_start_marker = selection_markers[0]
        selection_end_marker = selection_markers[1]

    marked_text, marker_offset = _insert_textbox_position_markers(
        text,
        caret_offset=cast(int, captured.caret_offset),
        selection_start=captured.selection_start,
        selection_end=captured.selection_end,
        caret_marker=caret_marker,
        selection_start_marker=selection_start_marker,
        selection_end_marker=selection_end_marker,
    )
    return _truncate_textbox_context_around_offset(
        marked_text,
        marker_offset,
        max_chars,
        max_tokens,
        tc_cfg=tc_cfg,
    )


def _has_usable_caret_offset(captured: TextBoxContext) -> bool:
    offset = captured.caret_offset
    return offset is not None and 0 <= offset <= len(captured.text)


def _get_nonempty_string(value: object, default: str) -> str:
    return value if isinstance(value, str) and value else default


def _insert_textbox_position_markers(
    text: str,
    *,
    caret_offset: int,
    selection_start: int | None = None,
    selection_end: int | None = None,
    caret_marker: str = "<|caret|>",
    selection_start_marker: str = "<|selection_start|>",
    selection_end_marker: str = "<|selection_end|>",
) -> tuple[str, int]:
    caret_offset = _clamp_text_offset(caret_offset, text)
    start = (
        _clamp_text_offset(selection_start, text)
        if selection_start is not None
        else caret_offset
    )
    end = (
        _clamp_text_offset(selection_end, text)
        if selection_end is not None
        else caret_offset
    )
    if end < start:
        start, end = end, start

    insertions: dict[int, list[tuple[int, str]]] = {}

    def add_marker(offset: int, priority: int, marker: str) -> None:
        insertions.setdefault(offset, []).append((priority, marker))

    has_selection = start != end
    if has_selection:
        add_marker(start, 10, selection_start_marker)
        add_marker(end, 20, selection_end_marker)
    add_marker(caret_offset, 30, caret_marker)

    consumed = 0
    rebuilt_parts: list[str] = []
    caret_marker_offset = 0
    for offset in sorted(insertions):
        rebuilt_parts.append(text[consumed:offset])
        consumed = offset
        for _, marker in sorted(insertions[offset], key=lambda item: item[0]):
            if marker == caret_marker:
                caret_marker_offset = sum(len(part) for part in rebuilt_parts)
            rebuilt_parts.append(marker)
    rebuilt_parts.append(text[consumed:])
    return "".join(rebuilt_parts), caret_marker_offset


def _clamp_text_offset(offset: int | None, text: str) -> int:
    if offset is None:
        return 0
    return max(0, min(int(offset), len(text)))


def _truncate_textbox_context_around_offset(
    text: str,
    offset: int,
    max_chars: int,
    max_tokens: int | None = None,
    *,
    tc_cfg: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    return _truncate_with_token_budget(
        max_chars,
        max_tokens,
        lambda budget: _truncate_textbox_context_around_offset_by_chars(
            text,
            offset,
            budget,
            tc_cfg,
        ),
    )


def _truncate_textbox_context_around_offset_by_chars(
    text: str,
    offset: int,
    max_chars: int,
    tc_cfg: Mapping[str, Any] | None,
) -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False

    tc_cfg = tc_cfg or {}
    marker = _get_nonempty_string(
        tc_cfg.get("truncate_marker"),
        _DEFAULT_TRUNCATE_MARKER,
    )
    if max_chars <= len(marker) + 32:
        return text[:max_chars], True

    offset = _clamp_text_offset(offset, text)
    first_budget = max_chars // 5
    last_budget = max_chars // 5
    middle_budget = max_chars - first_budget - last_budget - (2 * len(marker))

    if middle_budget < 128:
        middle_budget = max_chars - (2 * len(marker))
        if middle_budget <= 0:
            return text[:max_chars], True
        start = max(0, offset - middle_budget // 2)
        end = min(len(text), start + middle_budget)
        start = max(0, end - middle_budget)
        if start == 0:
            content_budget = max_chars - len(marker)
            return text[:content_budget] + marker, True
        if end == len(text):
            content_budget = max_chars - len(marker)
            return marker + text[-content_budget:], True
        return marker + text[start:end] + marker, True

    middle_start = max(0, offset - middle_budget // 2)
    middle_end = min(len(text), middle_start + middle_budget)
    middle_start = max(0, middle_end - middle_budget)

    head = text[:first_budget]
    middle = text[middle_start:middle_end]
    tail = text[-last_budget:]

    parts: list[str] = []
    if middle_start > len(head):
        parts.extend([head, marker])
    else:
        middle = text[:middle_end]
    parts.append(middle)
    if middle_end < len(text) - len(tail):
        parts.extend([marker, tail])
    else:
        parts[-1] = text[middle_start:]

    truncated = "".join(parts)
    if len(truncated) > max_chars:
        truncated = truncated[:max_chars]
    return truncated, True


def _truncate_with_token_budget(
    max_chars: int,
    max_tokens: int | None,
    truncator: Callable[[int], tuple[str, bool]],
) -> tuple[str, bool]:
    char_limited, was_truncated = truncator(max_chars)
    if max_tokens is None or max_tokens <= 0:
        return char_limited, was_truncated
    if _estimate_context_tokens(char_limited) <= max_tokens:
        return char_limited, was_truncated

    low = 1
    high = max(1, max_chars)
    best, _ = truncator(low)
    while low <= high:
        mid = (low + high) // 2
        candidate, _ = truncator(mid)
        if _estimate_context_tokens(candidate) <= max_tokens:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1

    return best, True


def _estimate_context_tokens(text: str) -> int:
    tokens = 0
    ascii_run = 0

    def flush_ascii_run() -> None:
        nonlocal tokens, ascii_run
        if ascii_run:
            tokens += max(1, (ascii_run + 3) // 4)
            ascii_run = 0

    for char in text:
        if char.isascii() and (char.isalnum() or char == "_"):
            ascii_run += 1
            continue

        flush_ascii_run()
        if char.isspace():
            continue
        tokens += 1

    flush_ascii_run()
    return tokens


def _format_active_textbox_state_message(
    state: ActiveTextBoxState | None,
) -> str | None:
    if state is None:
        return None

    fields: list[tuple[str, str]] = []
    for label, raw_value in (
        ("进程名", state.process_name),
        ("窗口标题", state.window_title),
        ("窗口类名", state.window_class_name),
        ("控件名称", state.control_name),
        ("控件类型", state.control_type),
        ("控件类名", state.control_class_name),
        ("Automation ID", state.automation_id),
    ):
        value = _normalize_active_state_value(raw_value)
        if value:
            fields.append((label, value))

    if not fields:
        return None
    details = "\n".join(f"- {label}：{value}" for label, value in fields)
    return (
        "# 控件状态\n"
        "以下是当前激活输入控件的环境状态，仅供判断目标应用、文档类型和预期格式参考：\n"
        f"{details}"
    )


def _normalize_active_state_value(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if not normalized:
        return None
    return normalized[:300]


def _has_punctuation_after_caret(captured: TextBoxContext | None) -> bool:
    if captured is None or (captured.source, captured.caret_source) not in {
        ("tsf", "tsf_selection"),
        ("uia_text", "uia_text_pattern2"),
    }:
        return False

    caret = captured.caret_offset
    return (
        caret is not None
        and 0 <= caret < len(captured.text)
        and captured.selection_start in (None, caret)
        and captured.selection_end in (None, caret)
        and captured.text[caret] in SENTENCE_END_PUNCTUATION + ".，,、；;：:‼⁇⁈⁉"
    )
