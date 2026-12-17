from __future__ import annotations

import asyncio
import logging

import pytest

from src.polish import foreground
from src.polish import llm_polish
from src.polish.postprocessors import (
    PolishPostprocessContext,
    run_polish_postprocessors,
)
from src.polish.providers.base import PolishCompletionResult
from src.polish.textbox_context import TextBoxContext
from tests.support.polish import request_context


def _captured(text: str, caret: int) -> TextBoxContext:
    return TextBoxContext(
        text=text,
        source="tsf",
        caret_offset=caret,
        selection_start=caret,
        selection_end=caret,
        caret_source="tsf_selection",
    )


def _run(text: str, captured: TextBoxContext | None) -> str:
    return run_polish_postprocessors(
        text,
        PolishPostprocessContext("首先需要关心你。", captured, None),
        {"smart_quotes": {"enabled": False}},
    )


@pytest.mark.parametrize(
    ("existing", "caret", "incoming", "expected"),
    [
        ("\n1. \n\n", 4, "1. 首先需要关心你。", "首先需要关心你。"),
        ("\n1.\n\n", 3, "1. 首先需要关心你。", " 首先需要关心你。"),
        ("1. ", 3, "1. 首先需要关心你。", "首先需要关心你。"),
        ("前文\r\n1. \r\n后文", 7, "1. 首先需要关心你。", "首先需要关心你。"),
        ("前文\r1. \r后文", 6, "1. 首先需要关心你。", "首先需要关心你。"),
        ("标题：", 3, "标题：内容", "内容"),
        ("- ", 2, "- 项目", "项目"),
        ("😀\n1. ", 5, "1. 内容", "内容"),
        ("1. ", 3, "1. 1. 内容", "1. 内容"),
        ("“标题”", 4, "“标题”内容", "内容"),
        ("  1. ", 5, "1. 内容", "内容"),
        ("\t标题：", 4, "标题：内容", "内容"),
        ("  标题： ", 6, "标题：内容", "内容"),
        ("  1. ", 5, "  1. 内容", "内容"),
        (
            "这比我们",
            4,
            "这比我们一开始讨论的那锅稀汤好太多了。",
            "一开始讨论的那锅稀汤好太多了。",
        ),
    ],
)
def test_exact_current_line_prefix_is_removed(existing, caret, incoming, expected):
    assert _run(incoming, _captured(existing, caret)) == expected


@pytest.mark.parametrize(
    ("existing", "caret", "incoming"),
    [
        ("1. ", 3, "1. "),  # Equal, not a strict prefix.
        ("1.", 2, "1. \n"),  # No meaningful result would remain.
        (" \t", 2, " \t内容"),
        ("\n\n", 1, "1. 内容"),
        ("前文1. ", 5, "1. 内容"),  # Suffix overlap is insufficient.
        ("1. 后文", 3, "1. 内容"),  # Caret is in the middle of a line.
        ("1. ", 0, "1. 内容"),
        ("1. ", -1, "1. 内容"),
        ("1. ", 99, "1. 内容"),
        ("1. ", 3, "１. 内容"),  # No character/whitespace normalization.
        ("  标题", 4, "标题"),  # Equal after trimming, not a strict prefix.
        ("  标题", 4, "标题 \n"),  # No meaningful result would remain.
        ("1. ", 3, "内容"),
        ("这比我们", 4, "完全不同的回答"),
        ("这比我们一开始讨论的那锅稀汤", 4, "这比我们一开始讨论的那锅稀汤好太多了。"),
        pytest.param("x" * 4096, 4096, "x" * 4096 + "内容", id="truncated-ascii"),
        pytest.param("😀" * 2048, 2048, "😀" * 2048 + "内容", id="truncated-utf16"),
    ],
)
def test_uncertain_or_nonmatching_line_is_preserved(existing, caret, incoming):
    assert _run(incoming, _captured(existing, caret)) == incoming


@pytest.mark.parametrize(
    "captured",
    [
        None,
        TextBoxContext("1. ", "tsf"),
        TextBoxContext("1. ", "tsf", caret_offset=3),
        TextBoxContext(
            "1. ", "tsf", caret_offset=3, selection_start=0, selection_end=3
        ),
        TextBoxContext(
            "1. ", "tsf", caret_offset=0, selection_start=3, selection_end=0
        ),
        TextBoxContext("1. ", "uia_value"),
        TextBoxContext(
            "1. ", "uia_text", caret_offset=3, selection_start=3, selection_end=3
        ),
    ],
)
def test_missing_position_selection_and_uia_do_not_trigger_filter(captured):
    assert _run("1. 内容", captured) == "1. 内容"


def test_uia_midline_overlap_preserves_complete_model_output():
    captured = TextBoxContext(
        "这比我们一开始讨论的那锅稀汤",
        "uia_text",
        caret_offset=4,
        selection_start=4,
        selection_end=4,
    )
    text = "这比我们一开始讨论的那锅稀汤好太多了。"
    assert _run(text, captured) == text


def test_filter_logs_one_info_event_only_when_text_changes(caplog):
    caplog.set_level(logging.INFO, logger="capswriter.polish.postprocessors")
    assert _run("1. 内容", _captured("1. ", 3)) == "内容"
    assert _run("其他内容", _captured("1. ", 3)) == "其他内容"
    records = [
        record
        for record in caplog.records
        if getattr(record, "diagnostic_event", None)
        == "polish.duplicate_current_line_prefix_removed"
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].diagnostic_fields == {
        "prefix": "1. ",
        "original_text": "1. 内容",
        "filtered_text": "内容",
        "source": "tsf",
    }


def test_polish_final_result_filters_prefix_with_real_postprocessor_chain(monkeypatch):
    context = request_context()
    context.captured_textbox_context = _captured("\n1. \n\n", 4)

    class Provider:
        async def complete(self, _request, **_kwargs):
            return PolishCompletionResult("1. 首先需要关心你。", 200)

    async def get_provider(_config):
        return Provider()

    async def no_preference(**_kwargs):
        return None

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(foreground, "get_polish_provider", get_provider)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message", no_preference
    )

    assert (
        asyncio.run(
            llm_polish.polish_text("首先需要关心你。", prepared_context=context)
        )
        == "首先需要关心你。"
    )
