from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import pytest

from src.polish import llm_polish
from src.polish.active_textbox_state import ActiveTextBoxState
from src.polish.llm_polish import PolishRequestContext
from src.polish.postprocessors import (
    DEFAULT_POLISH_POSTPROCESSORS,
    PolishPostprocessContext,
    run_polish_postprocessors,
)
from src.polish.postprocessors.duplicate_sentence_end_punctuation import (
    DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR,
)
from src.polish.postprocessors.duplicate_current_line_prefix import (
    DUPLICATE_CURRENT_LINE_PREFIX_POSTPROCESSOR,
)
from src.polish.postprocessors.smart_quotes import SMART_QUOTES_POSTPROCESSOR
from src.polish.providers.base import PolishCompletionResult
from src.polish.textbox_context import TextBoxContext


@dataclass
class _Processor:
    name: str
    transform: Callable[[str, PolishPostprocessContext], Any]
    enabled: bool = True

    def is_enabled(self, config: Mapping[str, Any]) -> bool:
        del config
        return self.enabled

    def process(self, text: str, context: PolishPostprocessContext) -> Any:
        return self.transform(text, context)


def _context() -> PolishPostprocessContext:
    return PolishPostprocessContext(
        source_text="私密 ASR 原文",
        textbox_context=TextBoxContext(
            text="私密文本框正文",
            source="uia_text",
            caret_offset=4,
            selection_start=4,
            selection_end=4,
        ),
        active_textbox_state=ActiveTextBoxState(
            source="uia",
            process_name="Code.exe",
        ),
    )


def test_postprocessors_run_in_registration_order_with_minimal_context():
    seen: list[tuple[str, PolishPostprocessContext]] = []

    def append(label: str):
        def transform(text: str, context: PolishPostprocessContext) -> str:
            seen.append((label, context))
            return f"{text}{label}"

        return transform

    context = _context()
    result = run_polish_postprocessors(
        "start",
        context,
        {},
        processors=(
            _Processor("first", append("-1")),
            _Processor("disabled", append("-disabled"), enabled=False),
            _Processor("second", append("-2")),
        ),
    )

    assert result == "start-1-2"
    assert seen == [("-1", context), ("-2", context)]
    assert context.source_text == "私密 ASR 原文"
    assert context.textbox_context is not None
    assert context.textbox_context.caret_offset == 4
    assert context.active_textbox_state is not None
    assert context.active_textbox_state.process_name == "Code.exe"


def test_postprocessor_receives_only_its_named_config_section():
    seen_config: list[Mapping[str, Any]] = []

    class InspectingProcessor:
        name = "inspect"

        def is_enabled(self, config: Mapping[str, Any]) -> bool:
            seen_config.append(config)
            return True

        def process(self, text: str, context: PolishPostprocessContext) -> str:
            del context
            return text

    result = run_polish_postprocessors(
        "text",
        _context(),
        {
            "prompt": "private prompt",
            "model": "private model",
            "inspect": {"enabled": True, "option": 1},
        },
        processors=(InspectingProcessor(),),
    )

    assert result == "text"
    assert seen_config == [{"enabled": True, "option": 1}]


def test_postprocessor_failures_preserve_input_and_continue_without_text_logs(caplog):
    def fail(text: str, _context: PolishPostprocessContext) -> str:
        raise RuntimeError(f"failure includes {text}")

    result = run_polish_postprocessors(
        "private polished text",
        _context(),
        {},
        processors=(
            _Processor("raises", fail),
            _Processor("wrong_type", lambda _text, _context: 42),
            _Processor("empty", lambda _text, _context: " \n"),
            _Processor("recovers", lambda text, _context: f"{text}!"),
        ),
    )

    assert result == "private polished text!"
    assert [record.diagnostic_event for record in caplog.records] == [
        "polish.postprocessor_failed",
        "polish.postprocessor_invalid_result",
        "polish.postprocessor_empty_result",
    ]
    assert "private polished text" not in caplog.text
    assert "私密 ASR 原文" not in caplog.text
    assert "私密文本框正文" not in caplog.text


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"smart_quotes": {"enabled": True}}, "她说“好的”。"),
        ({"smart_quotes": {"enabled": False}}, '她说"好的"。'),
    ],
)
def test_smart_quotes_is_the_first_configurable_builtin(config, expected):
    original = '她说"好的"。'

    assert (
        SMART_QUOTES_POSTPROCESSOR.is_enabled(config["smart_quotes"])
        is config["smart_quotes"]["enabled"]
    )
    assert (
        run_polish_postprocessors(
            original,
            _context(),
            config,
            processors=(SMART_QUOTES_POSTPROCESSOR,),
        )
        == expected
    )


def test_sentence_end_deduplication_is_the_second_builtin():
    assert DEFAULT_POLISH_POSTPROCESSORS == (
        DUPLICATE_CURRENT_LINE_PREFIX_POSTPROCESSOR,
        SMART_QUOTES_POSTPROCESSOR,
        DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR,
    )


@pytest.mark.parametrize("punctuation", ["。", "！", "？", "!", "?", "…", "｡", "．"])
def test_sentence_end_deduplication_removes_polished_terminal_punctuation(
    punctuation,
):
    context = PolishPostprocessContext(
        source_text="原文",
        textbox_context=TextBoxContext(
            text=f"前文{punctuation}后文",
            source="tsf",
            caret_offset=2,
            selection_start=2,
            selection_end=2,
        ),
        active_textbox_state=None,
    )

    assert (
        DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR.process(
            "润色结果？！", context
        )
        == "润色结果"
    )


def test_sentence_end_deduplication_uses_end_of_replaced_selection():
    context = PolishPostprocessContext(
        source_text="原文",
        textbox_context=TextBoxContext(
            text="前选区。后",
            source="tsf",
            caret_offset=1,
            selection_start=1,
            selection_end=3,
        ),
        active_textbox_state=None,
    )

    assert (
        DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR.process("润色结果。", context)
        == "润色结果"
    )


@pytest.mark.parametrize(
    "textbox_context",
    [
        None,
        TextBoxContext(text="前文。", source="tsf"),
        TextBoxContext(text="前文。", source="tsf", caret_offset=-1),
        TextBoxContext(text="前文。", source="tsf", caret_offset=3),
        TextBoxContext(text="前文 。", source="tsf", caret_offset=2),
        TextBoxContext(text="前文，后文", source="tsf", caret_offset=2),
    ],
)
def test_sentence_end_deduplication_preserves_text_without_exact_boundary_match(
    textbox_context,
):
    context = PolishPostprocessContext(
        source_text="原文",
        textbox_context=textbox_context,
        active_textbox_state=None,
    )

    assert (
        DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR.process("润色结果。", context)
        == "润色结果。"
    )


def test_sentence_end_deduplication_can_be_disabled():
    context = PolishPostprocessContext(
        source_text="原文",
        textbox_context=TextBoxContext(
            text="。后文",
            source="tsf",
            caret_offset=0,
            selection_start=0,
            selection_end=0,
        ),
        active_textbox_state=None,
    )

    assert not DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR.is_enabled(
        {"enabled": False}
    )
    assert (
        run_polish_postprocessors(
            "润色结果。",
            context,
            {"duplicate_sentence_end_punctuation": {"enabled": False}},
            processors=(DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR,),
        )
        == "润色结果。"
    )


def _request_context() -> PolishRequestContext:
    captured = TextBoxContext(
        text="前文后文",
        source="uia_text",
        caret_offset=2,
        selection_start=2,
        selection_end=2,
    )
    state = ActiveTextBoxState(source="uia", process_name="Code.exe")
    return PolishRequestContext(
        cfg={
            "enabled": True,
            "model": "openai/test-model",
            "smart_quotes": {"enabled": False},
        },
        provider_name="openai",
        provider_options={"reuse_client": True},
        base_url="https://example.test",
        api_key="test-key",
        model="openai/test-model",
        timeout_s=5,
        temperature=0,
        max_output_tokens=100,
        prompt="校对",
        session_constraint="",
        captured_textbox_context=captured,
        textbox_context="前文<|caret|>后文",
        textbox_context_has_position=True,
        active_textbox_state=state,
        vision_context=None,
        history=[],
        asr_history=[],
        lexicon_message=None,
        prepared_at=time.time(),
        timing={},
    )


def test_polish_text_runs_postprocessors_once_after_valid_provider_result(monkeypatch):
    context = _request_context()
    calls: list[tuple[str, PolishPostprocessContext, Mapping[str, Any]]] = []
    streamed = []

    class Provider:
        async def complete(self, _request, *, on_text, **_kwargs):
            await on_text("LLM 最终")
            await on_text("LLM 最终结果")
            return PolishCompletionResult("  LLM 最终结果  ", 200)

    async def get_provider(_config):
        return Provider()

    async def no_preference(**_kwargs):
        return None

    def run(text, postprocess_context, config):
        calls.append((text, postprocess_context, config))
        return f"{text}-processed"

    def replace_polish(text, *, stage):
        assert (text, stage) == ("LLM 最终结果-processed", "polish")
        assert streamed == ["LLM 最终", "LLM 最终结果"]
        return "替换后的润色结果"

    async def on_text(text):
        streamed.append(text)

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(llm_polish, "get_polish_provider", get_provider)
    monkeypatch.setattr(llm_polish, "run_polish_postprocessors", run)
    monkeypatch.setattr(llm_polish, "apply_regex_replacements", replace_polish)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message",
        no_preference,
    )

    result = asyncio.run(
        llm_polish.polish_text("ASR 原文", prepared_context=context, on_text=on_text)
    )

    assert result == "替换后的润色结果"
    assert len(calls) == 1
    text, postprocess_context, config = calls[0]
    assert text == "LLM 最终结果"
    assert postprocess_context.source_text == "ASR 原文"
    assert postprocess_context.textbox_context is context.captured_textbox_context
    assert postprocess_context.active_textbox_state is context.active_textbox_state
    assert config is context.cfg


def test_polish_text_skips_workspace_query_when_context_source_is_disabled(
    monkeypatch,
):
    context = _request_context()
    context.cfg["vscode_workspace_context"] = {"enabled": False}
    retrieval_started = []

    class Provider:
        async def complete(self, _request, **_kwargs):
            return PolishCompletionResult("完成", 200)

    class Bridge:
        query_workspace_symbol_contexts = pytest.fail

    async def get_provider(_config):
        return Provider()

    async def no_preference(**_kwargs):
        return None

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(llm_polish, "get_polish_provider", get_provider)
    monkeypatch.setattr(llm_polish, "run_polish_postprocessors", lambda text, *_: text)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message", no_preference
    )
    monkeypatch.setattr("src.tsf_ipc.get_tsf_speech_tip_bridge", lambda: Bridge())

    result = asyncio.run(
        llm_polish.polish_text(
            "调用 workspace symbol",
            prepared_context=context,
            on_symbol_retrieval_start=lambda: retrieval_started.append(True),
        )
    )

    assert result == "完成"
    assert retrieval_started == []


def test_polish_text_recalls_partial_workspace_match_and_keeps_other_companions(
    monkeypatch,
):
    import uuid

    from src.polish.workspace_symbols import WorkspaceSymbolContext

    context = _request_context()
    first_id, second_id = uuid.uuid4(), uuid.uuid4()
    first = WorkspaceSymbolContext(
        first_id,
        workspace_name="previous workspace",
        symbols=(("entry_write", 12, "file:///first.c"),),
        companion_handle=1,
    )
    second = WorkspaceSymbolContext(
        second_id,
        symbols=(("dispatch_queue", 12, "file:///second.c"),),
        companion_handle=2,
    )
    targeted = WorkspaceSymbolContext(
        uuid.uuid4(),
        workspace_name="current workspace",
        symbols=(("entry_write_instance", 12, "file:///first.c"),),
        recall_queries=("entry_write_instance",),
        companion_handle=1,
    )
    queries = []
    requests = []

    class Bridge:
        async def query_workspace_symbol_contexts(self, text=""):
            queries.append(text)
            return (targeted,) if text else (first, second)

    class Provider:
        async def complete(self, request, **_kwargs):
            requests.append(request)
            return PolishCompletionResult("完成", 200)

    async def get_provider(_config):
        return Provider()

    async def no_preference(**_kwargs):
        return None

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(llm_polish, "get_polish_provider", get_provider)
    monkeypatch.setattr(llm_polish, "run_polish_postprocessors", lambda text, *_: text)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message", no_preference
    )
    monkeypatch.setattr("src.tsf_ipc.get_tsf_speech_tip_bridge", lambda: Bridge())

    result = asyncio.run(
        llm_polish.polish_text(
            "调用 dispatch queue，然后 entry write instance",
            prepared_context=context,
        )
    )

    assert result == "完成"
    assert queries == ["", "entry write instance"]
    reference = next(
        message["content"]
        for message in requests[0].messages
        if message["content"].startswith("# VS Code 工程上下文")
    )
    assert "`dispatch_queue`" in reference
    assert "`entry_write_instance`" in reference
    assert "`entry_write`" not in reference
    assert "current workspace" in reference
    assert "previous workspace" not in reference


@pytest.mark.parametrize(
    ("spoken", "name", "targeted_query"),
    [
        ("调用 下划线v", "_v", None),
        ("调用 v下划线", "v_", None),
        ("调用 Disptcher", "Dispatcher", "Disptcher"),
        ("调用 disptcher", "Dispatcher", "disptcher"),
        ("看一下 Disptcher 的调用", "Dispatcher", "Disptcher"),
        ("Disptcher", "Dispatcher", "Disptcher"),
    ],
)
def test_polish_uses_short_spoken_names_and_title_case_typo_candidates(
    monkeypatch, spoken, name, targeted_query
):
    import uuid

    from src.polish.workspace_symbols import WorkspaceSymbolContext

    context = _request_context()
    workspace = WorkspaceSymbolContext(
        uuid.uuid4(), symbols=((name, 12, "file:///sample.c"),)
    )
    queries = []
    requests = []

    class Bridge:
        async def query_workspace_symbol_contexts(self, text=""):
            queries.append(text)
            return (workspace,) if not text else ()

    class Provider:
        async def complete(self, request, **_kwargs):
            requests.append(request)
            return PolishCompletionResult("完成", 200)

    async def get_provider(_config):
        return Provider()

    async def no_preference(**_kwargs):
        return None

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(llm_polish, "get_polish_provider", get_provider)
    monkeypatch.setattr(llm_polish, "run_polish_postprocessors", lambda text, *_: text)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message", no_preference
    )
    monkeypatch.setattr("src.tsf_ipc.get_tsf_speech_tip_bridge", lambda: Bridge())

    assert (
        asyncio.run(llm_polish.polish_text(spoken, prepared_context=context)) == "完成"
    )
    assert queries == (["", targeted_query] if targeted_query else [""])
    assert any(
        message["content"].startswith("# VS Code 工程上下文")
        and f"`{name}`" in message["content"]
        for message in requests[0].messages
    )


@pytest.mark.parametrize("provider_text", ["", " \n"])
def test_polish_text_does_not_postprocess_empty_provider_results(
    monkeypatch,
    provider_text,
):
    context = _request_context()

    class Provider:
        async def complete(self, _request, **_kwargs):
            return PolishCompletionResult(provider_text, 200)

    async def get_provider(_config):
        return Provider()

    async def no_preference(**_kwargs):
        return None

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(llm_polish, "get_polish_provider", get_provider)
    postprocess = pytest.fail
    monkeypatch.setattr(llm_polish, "run_polish_postprocessors", postprocess)
    monkeypatch.setattr(llm_polish, "apply_regex_replacements", pytest.fail)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message",
        no_preference,
    )

    assert (
        asyncio.run(llm_polish.polish_text("ASR 原文", prepared_context=context))
        == "ASR 原文"
    )

    with pytest.raises(ValueError, match="no usable text"):
        asyncio.run(
            llm_polish.polish_text(
                "ASR 原文",
                prepared_context=context,
                raise_on_failure=True,
            )
        )


def test_polish_text_does_not_postprocess_provider_failure(monkeypatch):
    context = _request_context()

    class Provider:
        async def complete(self, _request, **_kwargs):
            raise RuntimeError("provider unavailable")

    async def get_provider(_config):
        return Provider()

    async def no_preference(**_kwargs):
        return None

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(llm_polish, "get_polish_provider", get_provider)
    monkeypatch.setattr(llm_polish, "run_polish_postprocessors", pytest.fail)
    monkeypatch.setattr(llm_polish, "apply_regex_replacements", pytest.fail)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message",
        no_preference,
    )

    assert (
        asyncio.run(llm_polish.polish_text("ASR 原文", prepared_context=context))
        == "ASR 原文"
    )

    with pytest.raises(RuntimeError, match="provider unavailable"):
        asyncio.run(
            llm_polish.polish_text(
                "ASR 原文",
                prepared_context=context,
                raise_on_failure=True,
            )
        )


def test_polish_text_does_not_postprocess_when_polishing_is_skipped(monkeypatch):
    monkeypatch.setattr(llm_polish, "should_polish_text", lambda _text: False)
    monkeypatch.setattr(llm_polish, "run_polish_postprocessors", pytest.fail)
    monkeypatch.setattr(llm_polish, "prefetch_polish_request_context", pytest.fail)

    assert asyncio.run(llm_polish.polish_text("ASR 原文")) == "ASR 原文"
