import asyncio

import pytest

from src.polish import context_rules, foreground, llm_polish
from src.polish.active_textbox_state import ActiveTextBoxState
from src.polish.providers.base import PolishCompletionResult


def test_rules_keep_order_and_only_explicit_true_strips_punctuation():
    state = ActiveTextBoxState(
        source="uia", process_name=" Editor.EXE ", is_enabled=True
    )
    rules = [
        {"match": {"unknown": True}, "strip_trailing_sentence_punctuation": True},
        {
            "match": {"process_name": "editor.exe", "is_enabled": False},
            "instruction": "wrong",
        },
        {
            "match": [{"source": "uia"}, {"process_name": "editor.exe"}],
            "instruction": " first ",
        },
        {
            "match": {"process_name": "editor.exe"},
            "instruction": "second",
            "strip_trailing_sentence_punctuation": 1,
        },
    ]
    assert context_rules._match_context_rules(rules, state) == ["first", "second"]
    assert not context_rules._should_strip_trailing_sentence_punctuation(rules, state)
    rules.append(
        {"match": {"source": "uia"}, "strip_trailing_sentence_punctuation": True}
    )
    assert context_rules._should_strip_trailing_sentence_punctuation(rules, state)


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("override", ["", "openai/translator"])
def test_translation_applies_foreground_profile_and_closes_private_client(
    monkeypatch, failure, override
):
    calls = []
    model = override or "openai/example"
    cfg = {
        "model": "openai/example",
        "translation_model": override,
        "temperature": "0.25",
        "max_output_tokens": "321",
        "timeout": 17,
        "litellm": {
            "api_base": "https://example.invalid",
            "model_profiles": {
                model: {
                    "foreground": {"reasoning_effort": "low", "extra_body": {"x": 1}}
                }
            },
        },
    }

    class Provider:
        async def complete(self, request, **kwargs):
            calls.append(request)
            if failure:
                raise TimeoutError
            return PolishCompletionResult("ok", 200)

        async def close(self):
            calls.append("closed")

    async def factory(config):
        calls.append(config)
        return Provider()

    monkeypatch.setenv("LLM_POLISH_REUSE_HTTP_CLIENT", "off")
    monkeypatch.setattr(llm_polish, "_cfg", lambda: cfg)
    monkeypatch.setattr(foreground, "get_polish_provider", factory)
    if failure:
        with pytest.raises(TimeoutError):
            asyncio.run(llm_polish.translate_text("source"))
    else:
        assert asyncio.run(llm_polish.translate_text("source")) == "ok"

    config, request, closed = calls
    assert llm_polish.get_polish_model_name() == "openai/example"
    assert config.base_url == "https://example.invalid"
    assert config.timeout_s == 17
    assert "api_base" not in config.options
    assert "api_base" in cfg["litellm"]
    assert (request.model, request.temperature, request.max_output_tokens) == (
        model,
        0.25,
        321,
    )
    assert request.reasoning_effort == "low"
    assert request.extra_body == {"x": 1}
    assert closed == "closed"
