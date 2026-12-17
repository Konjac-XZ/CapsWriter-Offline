import pytest

from src.polish.active_textbox_state import ActiveTextBoxState
from src.polish.textbox_formatting import (
    _estimate_context_tokens,
    _format_active_textbox_state_message,
    _format_textbox_context,
    _has_punctuation_after_caret,
)
from src.polish.textbox_context import TextBoxContext


@pytest.mark.parametrize(
    ("offset", "expected"),
    [(1, "甲[^乙\r\n]丙"), (4, "甲[乙\r\n]^丙")],
)
def test_reverse_selection_orders_shared_markers(offset: int, expected: str) -> None:
    captured = TextBoxContext(
        text="甲乙\r\n丙",
        source="uia_text",
        caret_offset=offset,
        selection_start=4,
        selection_end=1,
    )
    config = {"caret_marker": "^", "selection_markers": ["[", "]"]}
    assert _format_textbox_context(captured, 100, tc_cfg=config) == (expected, False)


@pytest.mark.parametrize(
    ("caret_source", "end", "expected"),
    [
        ("uia_text_pattern2", 1, True),
        ("uia_text_pattern2", 2, False),
        (None, 1, False),
    ],
)
def test_punctuation_requires_reliable_collapsed_caret(
    caret_source: str | None, end: int, expected: bool
) -> None:
    captured = TextBoxContext(
        text="好，继续",
        source="uia_text",
        caret_source=caret_source,
        caret_offset=1,
        selection_start=1,
        selection_end=end,
    )
    assert _has_punctuation_after_caret(captured) is expected


def test_token_estimate_separates_ascii_runs_and_counts_unicode() -> None:
    assert _estimate_context_tokens("a_bcd\t汉🙂。\n123") == 6


def test_control_fields_omit_blanks_and_limit_normalized_values() -> None:
    state = ActiveTextBoxState(
        source="uia",
        process_name="  ",
        window_title="  abc\r\n def ",
        automation_id="x" * 301,
    )
    message = _format_active_textbox_state_message(state)
    assert message is not None
    assert message.splitlines()[2:] == [
        "- 窗口标题：abc def",
        "- Automation ID：" + "x" * 300,
    ]
