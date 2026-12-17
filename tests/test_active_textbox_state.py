import asyncio
import time

from src.infra.runtime_logging import TRACE_LEVEL
from src.polish import request_context, foreground
from src.polish import active_textbox_state
from src.polish.active_textbox_state import ActiveTextBoxState
from src.polish import llm_polish
from src.polish.llm_polish import PolishRequestContext
from src.polish.providers.base import PolishCompletionResult
from src.polish.textbox_context import TextBoxContext


def test_capture_prefers_uia_state(monkeypatch, caplog):
    uia = ActiveTextBoxState(
        source="uia",
        process_name="Code.exe",
        window_title="project - Visual Studio Code",
        control_type="document",
    )
    fallback_calls = []
    monkeypatch.setattr(active_textbox_state.platform, "system", lambda: "Windows")
    monkeypatch.setattr(active_textbox_state, "_capture_via_uia", lambda: uia)
    monkeypatch.setattr(
        active_textbox_state,
        "_capture_via_win32",
        lambda: fallback_calls.append(True),
    )
    caplog.set_level(
        TRACE_LEVEL,
        logger="capswriter.polish.active_textbox_state",
    )

    assert active_textbox_state.get_active_textbox_state() is uia
    assert fallback_calls == []
    assert "captured source=uia process=Code.exe" in caplog.text
    assert "fields=process_name,window_title,control_type" in caplog.text
    assert "project - Visual Studio Code" not in caplog.text


def test_capture_falls_back_to_win32_when_uia_fails(monkeypatch, caplog):
    fallback = ActiveTextBoxState(
        source="win32_focus",
        process_name="notepad.exe",
        window_title="notes.txt - Notepad",
        control_class_name="RichEditD2DPT",
    )
    monkeypatch.setattr(active_textbox_state.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        active_textbox_state,
        "_capture_via_uia",
        lambda: (_ for _ in ()).throw(RuntimeError("UIA unavailable")),
    )
    monkeypatch.setattr(
        active_textbox_state,
        "_capture_via_win32",
        lambda: fallback,
    )
    caplog.set_level(
        TRACE_LEVEL,
        logger="capswriter.polish.active_textbox_state",
    )

    assert active_textbox_state.get_active_textbox_state() is fallback
    assert "fallback from=uia to=win32 reason=uia_error:RuntimeError" in caplog.text
    assert "captured source=win32_focus process=notepad.exe" in caplog.text
    assert "notes.txt - Notepad" not in caplog.text


def test_capture_falls_back_when_uia_state_has_no_metadata(monkeypatch):
    fallback = ActiveTextBoxState(
        source="win32_foreground",
        process_name="app.exe",
    )
    monkeypatch.setattr(active_textbox_state.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        active_textbox_state,
        "_capture_via_uia",
        lambda: ActiveTextBoxState(source="uia"),
    )
    monkeypatch.setattr(
        active_textbox_state,
        "_capture_via_win32",
        lambda: fallback,
    )

    assert active_textbox_state.get_active_textbox_state() is fallback


def test_capture_honors_existing_process_exclusions(monkeypatch):
    state = ActiveTextBoxState(source="uia", process_name="WindowsTerminal.exe")
    monkeypatch.setattr(active_textbox_state.platform, "system", lambda: "Windows")
    monkeypatch.setattr(active_textbox_state, "_capture_via_uia", lambda: state)

    assert (
        active_textbox_state.get_active_textbox_state(
            excluded_process_names=("windowsterminal.exe",),
        )
        is None
    )


def test_notepad_plus_plus_control_name_is_placeholder_without_reading_uia_name():
    class Element:
        @property
        def CurrentName(self):
            raise AssertionError("Notepad++ UIA name must not be read")

    assert (
        active_textbox_state._get_uia_control_name(Element(), "Notepad++.EXE") == "N/A"
    )


def test_other_process_control_name_still_uses_uia_name():
    class Element:
        CurrentName = "Editor"

    assert active_textbox_state._get_uia_control_name(Element(), "Code.exe") == "Editor"


def test_prefetch_captures_rich_state_independently_from_tsf_context(monkeypatch):
    captured = TextBoxContext(
        text="TSF 正文",
        source="tsf",
        process_id=42,
        process_name="Code.exe",
    )
    state = ActiveTextBoxState(
        source="uia",
        process_id=42,
        process_name="Code.exe",
        window_title="project - Visual Studio Code",
        control_name="Editor",
        control_type="document",
    )
    prepared = object()
    prepare_options = {}

    class Registry:
        async def capture(self, _options):
            return captured

    monkeypatch.setattr(request_context, "is_llm_polish_enabled", lambda: True)
    monkeypatch.setattr(request_context, "_qwen_asr_context_enabled", lambda: False)
    monkeypatch.setattr(request_context, "_qwen_asr_textbox_enabled", lambda: False)
    monkeypatch.setattr(
        request_context,
        "_cfg",
        lambda: {
            "textbox_context": {"enabled": True},
            "active_textbox_state": {"enabled": True},
        },
    )
    monkeypatch.setattr(
        "src.polish.context_providers.DEFAULT_CONTEXT_PROVIDER_REGISTRY",
        Registry(),
    )
    monkeypatch.setattr(
        request_context, "get_active_textbox_state", lambda **_kwargs: state
    )

    def prepare(**kwargs):
        prepare_options.update(kwargs)
        return prepared

    monkeypatch.setattr(request_context, "_prepare_polish_request_context", prepare)

    assert asyncio.run(request_context.prefetch_request_context()) is prepared
    assert prepare_options["captured_textbox_context"] is captured
    assert prepare_options["active_textbox_state"] is state
    assert prepare_options["active_textbox_state_prepared"] is True


def test_prefetch_state_does_not_enable_textbox_context_capture(monkeypatch):
    state = ActiveTextBoxState(source="uia", process_name="Code.exe")
    prepared = object()
    prepare_options = {}

    class Registry:
        async def capture(self, _options):
            raise AssertionError("textbox context capture should remain disabled")

    monkeypatch.setattr(request_context, "is_llm_polish_enabled", lambda: True)
    monkeypatch.setattr(request_context, "_qwen_asr_context_enabled", lambda: False)
    monkeypatch.setattr(request_context, "_qwen_asr_textbox_enabled", lambda: False)
    monkeypatch.setattr(
        request_context,
        "_cfg",
        lambda: {
            "textbox_context": {"enabled": False},
            "active_textbox_state": {"enabled": True},
        },
    )
    monkeypatch.setattr(
        "src.polish.context_providers.DEFAULT_CONTEXT_PROVIDER_REGISTRY",
        Registry(),
    )
    monkeypatch.setattr(
        request_context, "get_active_textbox_state", lambda **_kwargs: state
    )

    def prepare(**kwargs):
        prepare_options.update(kwargs)
        return prepared

    monkeypatch.setattr(request_context, "_prepare_polish_request_context", prepare)

    assert asyncio.run(request_context.prefetch_request_context()) is prepared
    assert prepare_options["captured_textbox_context"] is None
    assert prepare_options["active_textbox_state"] is state


def test_polish_request_attaches_state_message_and_logs_outcome(monkeypatch, caplog):
    captured_messages = []

    class FakeProvider:
        async def complete(self, request, **_kwargs):
            captured_messages.extend(request.messages)
            return PolishCompletionResult("润色结果", 200)

    async def fake_get_provider(_config):
        return FakeProvider()

    async def no_preference(**_kwargs):
        return None

    state = ActiveTextBoxState(
        source="uia",
        process_name="Code.exe",
        window_title="private project title",
        control_type="document",
        has_keyboard_focus=True,
    )
    context = PolishRequestContext(
        cfg={"enabled": True, "active_textbox_state": {"enabled": True}},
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
        captured_textbox_context=None,
        textbox_context=None,
        textbox_context_has_position=False,
        active_textbox_state=state,
        vision_context=None,
        history=[],
        asr_history=[],
        lexicon_message=None,
        prepared_at=time.time(),
        timing={},
    )
    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(foreground, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(
        "src.personalization.retrieval.retrieve_rule_message",
        no_preference,
    )
    caplog.set_level(TRACE_LEVEL, logger="capswriter.polish.llm")

    request_contexts: list[PolishRequestContext] = []
    result = asyncio.run(
        llm_polish.polish_text(
            "ASR 原文",
            prepared_context=context,
            on_request_context=request_contexts.append,
        )
    )

    assert result == "润色结果"
    assert request_contexts == [context]
    state_messages = [
        message["content"]
        for message in captured_messages
        if "当前激活输入控件的环境状态" in message["content"]
    ]
    assert len(state_messages) == 1
    assert "进程名：Code.exe" in state_messages[0]
    assert "窗口标题：private project title" in state_messages[0]
    assert "enabled=True captured=True attached=True source=uia process=Code.exe" in (
        caplog.text
    )
    assert "private project title" not in caplog.text
