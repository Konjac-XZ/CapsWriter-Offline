"""Stable request fixture shared by postprocessing tests."""

import time

from src.polish.active_textbox_state import ActiveTextBoxState
from src.polish.llm_polish import PolishRequestContext
from src.polish.textbox_context import TextBoxContext


def request_context() -> PolishRequestContext:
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
