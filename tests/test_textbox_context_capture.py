import logging
from unittest.mock import Mock, patch

import pytest

from src.polish.textbox_context import (
    _UiaTextResult,
    _get_range_endpoint_offset,
    get_active_textbox_context,
    has_meaningful_textbox_text,
)


def _capture_patches():
    return (
        patch("src.polish.textbox_context.platform.system", return_value="Windows"),
        patch("src.polish.textbox_context._get_focused_hwnd", return_value=123),
        patch("src.polish.textbox_context._get_class_name", return_value="Edit"),
        patch("src.polish.textbox_context._get_window_process_id", return_value=456),
        patch("src.polish.textbox_context._safe_process_name", return_value="app.exe"),
        patch(
            "src.polish.textbox_context._read_text_via_uia",
            return_value=(None, 123, "Edit"),
        ),
    )


def test_invisible_only_text_is_not_meaningful():
    for text in (None, "", " \t\r\n", "\u200b", "\ufeff", "\x00\u200d\ufe0f"):
        assert not has_meaningful_textbox_text(text)


def test_visible_text_remains_meaningful():
    for text in ("上下文", "...", "👩\u200d💻"):
        assert has_meaningful_textbox_text(text)


@pytest.mark.parametrize(
    ("prefix", "expected_offset"), [("", 0), ("前文", 2), (None, None)]
)
def test_uia_range_distinguishes_empty_prefix_from_missing_text(
    prefix, expected_offset
):
    document_range = Mock()
    document_range.Clone.return_value.GetText.return_value = prefix

    assert _get_range_endpoint_offset(document_range, Mock(), 0) == expected_offset


def test_uia_does_not_return_invisible_only_context():
    patches = _capture_patches()
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patch(
            "src.polish.textbox_context._read_text_via_uia",
            return_value=(
                _UiaTextResult(text="\u200b", source="uia_text"),
                123,
                "Edit",
            ),
        ),
    ):
        context = get_active_textbox_context()

    assert context is None


def test_uia_capture_log_includes_source_metadata_and_full_text(caplog):
    patches = _capture_patches()
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patch(
            "src.polish.textbox_context._read_text_via_uia",
            return_value=(
                _UiaTextResult(
                    text="完整 UIA 正文",
                    source="uia_text",
                    caret_offset=4,
                    selection_start=2,
                    selection_end=4,
                ),
                123,
                "Scintilla",
            ),
        ),
        caplog.at_level(logging.DEBUG, logger="src.polish.textbox_context"),
    ):
        context = get_active_textbox_context()

    assert context is not None
    assert "source=uia_text process=app.exe pid=456" in caplog.text
    assert "class=Scintilla" in caplog.text
    assert "caret=4 selection_start=2 selection_end=4" in caplog.text
    assert "text='完整 UIA 正文'" in caplog.text


def test_uia_failure_log_records_missing_pattern_text(caplog):
    patches = _capture_patches()
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        caplog.at_level(logging.DEBUG, logger="src.polish.textbox_context"),
    ):
        assert get_active_textbox_context() is None

    assert "UIA context unavailable reason=no_pattern_text" in caplog.text
