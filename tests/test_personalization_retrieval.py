import asyncio
import logging
import time

from src.infra.runtime_logging import TRACE_LEVEL
from src.personalization import retrieval
from src.personalization.retrieval import get_retrieval_settings
from src.personalization.store import RetrievedRule
from src.polish import foreground
from src.polish import llm_polish
from src.polish.active_textbox_state import ActiveTextBoxState
from src.polish.request_context import PolishRequestContext
from src.polish.prompt_builder import _build_messages
from src.polish.providers.base import PolishCompletionResult, PolishUsage


def test_personalization_is_opt_in():
    assert get_retrieval_settings({}).enabled is False
    settings = get_retrieval_settings({"personalization": {"enabled": True}})
    assert settings.enabled
    assert settings.fuzzy_enabled
    assert settings.pinyin_enabled

    disabled_fallbacks = get_retrieval_settings(
        {
            "personalization": {
                "enabled": True,
                "retrieval": {
                    "fuzzy_enabled": False,
                    "pinyin_enabled": False,
                },
            }
        }
    )
    assert disabled_fallbacks.enabled
    assert not disabled_fallbacks.fuzzy_enabled
    assert not disabled_fallbacks.pinyin_enabled


def _retrieve(monkeypatch, rules: list[RetrievedRule], max_chars: int):
    monkeypatch.setattr(retrieval, "search_rules", lambda *_args, **_kwargs: rules)
    return asyncio.run(
        retrieval.retrieve_rule_message(
            cfg={
                "personalization": {
                    "enabled": True,
                    "retrieval": {"max_prompt_chars": max_chars},
                }
            },
            asr_text="Type Script",
            textbox_context=None,
        )
    )


def test_rendered_preferences_are_labeled_reference_data_before_asr(monkeypatch):
    preference = RetrievedRule(
        id=1,
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        matched_keywords=("internal-lookup-only",),
        evidence_count=1,
        score=5,
    )
    result = _retrieve(monkeypatch, [preference], 1000)
    assert result is not None
    assert result.rule_ids == (preference.id,)
    rendered = result.text
    assert '首选值="TypeScript"' in rendered
    assert '避免值=["Type Script"]' in rendered
    assert "internal-lookup-only" not in rendered
    assert "命中词=" not in rendered
    assert "类型=" not in rendered
    assert rendered.startswith("# 动态纠错记录\n\n")
    assert "只在当前内容确实相关时用于校对" in rendered

    messages = _build_messages(
        "系统规则",
        "ASR 原文",
        None,
        None,
        session_constraint="当前任务优先",
        learned_rule_message=rendered,
    )

    assert messages[0]["role"] == "system"
    assert "当前任务优先" not in messages[0]["content"]
    assert messages[1]["role"] == "user"
    assert "当前任务优先" in messages[1]["content"]
    assert messages[-2]["content"] == rendered
    assert all("internal-lookup-only" not in item["content"] for item in messages)
    assert messages[-1]["content"].endswith("ASR 原文")


def test_stable_lexicon_precedes_dynamic_context_and_preferences_follow_history():
    messages = _build_messages(
        "系统规则",
        "ASR 原文",
        "文本框上下文",
        "视觉摘要",
        history=["第一条历史"],
        lexicon_message="固定用户词库",
        session_constraint="当前任务约束",
        learned_rule_message="本次命中的长期偏好",
        active_textbox_state=ActiveTextBoxState(
            source="test",
            process_name="Code.exe",
        ),
    )
    contents = [message["content"] for message in messages]

    lexicon_index = contents.index("固定用户词库")
    active_state_index = next(
        index for index, content in enumerate(contents) if "Code.exe" in content
    )
    vision_index = next(
        index for index, content in enumerate(contents) if "视觉摘要" in content
    )
    history_index = next(
        index for index, content in enumerate(contents) if "第一条历史" in content
    )
    preference_index = contents.index("本次命中的长期偏好")
    textbox_index = next(
        index for index, content in enumerate(contents) if "文本框上下文" in content
    )

    assert lexicon_index < active_state_index < vision_index
    assert history_index < preference_index < textbox_index
    assert messages[-1]["content"].endswith("ASR 原文")


def test_rendering_drops_whole_entries_instead_of_truncating_data(monkeypatch):
    preference = RetrievedRule(
        id=1,
        preferred_value="x" * 500,
        avoid_values=(),
        matched_keywords=("表达",),
        evidence_count=2,
        score=5,
    )

    assert _retrieve(monkeypatch, [preference], 200) is None


def test_usage_counts_only_preferences_in_rendered_prompt(monkeypatch):
    short = RetrievedRule(
        id=1,
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        matched_keywords=("Type Script",),
        evidence_count=1,
        score=5,
    )
    oversized = RetrievedRule(
        id=2,
        preferred_value="x" * 500,
        avoid_values=(),
        matched_keywords=("表达",),
        evidence_count=2,
        score=4,
    )
    message = _retrieve(monkeypatch, [short, oversized], 200)

    assert message is not None
    assert "TypeScript" in message.text
    assert "x" * 500 not in message.text
    assert message.rule_ids == (1,)


def test_every_polish_request_retrieves_and_attaches_matching_preferences(
    monkeypatch,
    caplog,
):
    captured_messages = []
    recorded_usage: list[tuple[int, ...]] = []

    class FakeProvider:
        async def complete(self, request, **_kwargs):
            captured_messages.extend(request.messages)
            return PolishCompletionResult(
                "润色结果",
                200,
                PolishUsage(
                    prompt_tokens=1000,
                    cached_tokens=750,
                    completion_tokens=20,
                ),
            )

    async def fake_get_provider(config):
        return FakeProvider()

    def fake_search(asr_text, textbox_context, **_kwargs):
        assert asr_text == "Type Script"
        assert textbox_context == "前端项目"
        return [
            RetrievedRule(
                id=42,
                preferred_value="TypeScript",
                avoid_values=("Type Script",),
                matched_keywords=("internal-lookup-only",),
                evidence_count=1,
                score=5,
            )
        ]

    context = PolishRequestContext(
        cfg={"enabled": True, "personalization": {"enabled": True}},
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
        textbox_context="前端项目",
        textbox_context_has_position=False,
        active_textbox_state=None,
        vision_context=None,
        history=[],
        asr_history=[],
        lexicon_message=None,
        prepared_at=time.time(),
        timing={},
    )
    monkeypatch.setattr(llm_polish, "_cfg", lambda: {"enabled": True})
    monkeypatch.setattr(foreground, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(retrieval, "search_rules", fake_search)
    monkeypatch.setattr(
        "src.personalization.store.record_rule_usage",
        lambda ids: recorded_usage.append(tuple(ids)),
    )
    caplog.set_level(TRACE_LEVEL, logger="capswriter.polish.llm")

    result = asyncio.run(
        llm_polish.polish_text("Type Script", prepared_context=context)
    )

    assert result == "润色结果"
    assert any(
        '首选值="TypeScript"; 避免值=["Type Script"]' in message["content"]
        for message in captured_messages
    )
    assert all(
        "internal-lookup-only" not in message["content"]
        and "命中词=" not in message["content"]
        for message in captured_messages
    )
    assert captured_messages[-1]["content"].endswith("Type Script")
    assert recorded_usage == [(42,)]
    assert "cached_tokens=750" in caplog.text
    assert "cache_hit_ratio=0.7500" in caplog.text


def test_retrieval_failure_logs_warning_and_polish_continues(monkeypatch, caplog):
    class FakeProvider:
        async def complete(self, _request, **_kwargs):
            return PolishCompletionResult("润色结果", 200)

    async def fake_get_provider(_config):
        return FakeProvider()

    async def failed_retrieve(**_kwargs):
        raise RuntimeError("retrieval unavailable")

    context = PolishRequestContext(
        cfg={"enabled": True, "personalization": {"enabled": True}},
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
        active_textbox_state=None,
        vision_context=None,
        history=[],
        asr_history=[],
        lexicon_message=None,
        prepared_at=time.time(),
        timing={},
    )
    monkeypatch.setattr(llm_polish, "_cfg", lambda: {"enabled": True})
    monkeypatch.setattr(foreground, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(retrieval, "retrieve_rule_message", failed_retrieve)

    with caplog.at_level(logging.WARNING, logger="capswriter.polish.llm"):
        result = asyncio.run(
            llm_polish.polish_text("Type Script", prepared_context=context)
        )

    assert result == "润色结果"
    assert any(
        getattr(record, "diagnostic_event", None) == "personalization.retrieval.failed"
        and record.levelno == logging.WARNING
        for record in caplog.records
    )
