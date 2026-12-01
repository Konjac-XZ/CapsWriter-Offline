import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
import pytest

from src.polish.llm_polish import (
    _build_messages,
    _estimate_context_tokens,
    _format_textbox_context,
    _insert_textbox_position_markers,
    remove_textbox_duplicate_prefix,
    _truncate_textbox_context,
)
from src.polish.textbox_context import TextBoxContext


@pytest.mark.parametrize(
    ("text", "caret", "selection_end", "source", "caret_source", "enabled", "warn"),
    [
        ("前文！后文", 2, 2, "tsf", "tsf_selection", True, True),
        ("?后文", 0, 0, "tsf", "tsf_selection", True, True),
        ("前文，后文", 2, 2, "tsf", "tsf_selection", True, True),
        ("前文.", 2, 2, "uia_text", "uia_text_pattern2", True, True),
        ("前文 ？", 2, 2, "tsf", "tsf_selection", True, False),
        ("前文", 2, 2, "tsf", "tsf_selection", True, False),
        ("前文A？", 2, 2, "tsf", "tsf_selection", True, False),
        ("前文！后文", 2, 3, "tsf", "tsf_selection", True, False),
        ("前文！", 2, 2, "uia_text", "uia_selection_fallback", True, False),
        ("前文！", 2, 2, "tsf", "tsf_selection", False, False),
    ],
)
def test_polish_request_warns_about_punctuation_immediately_after_caret(
    monkeypatch, text, caret, selection_end, source, caret_source, enabled, warn
):
    from src.polish import llm_polish

    cfg = {
        "enabled": True,
        "model": "openai/test-model",
        "textbox_context": {"enabled": enabled, "max_chars": 1},
    }
    captured = TextBoxContext(
        text=text,
        source=source,
        caret_source=caret_source,
        caret_offset=caret,
        selection_start=caret,
        selection_end=selection_end,
    )
    monkeypatch.setattr(llm_polish, "_cfg", lambda: cfg)
    monkeypatch.setattr(llm_polish, "_get_env", lambda _name, default=None: default)
    monkeypatch.setattr(llm_polish, "get_recent_vision_context_summary", lambda: None)
    monkeypatch.setattr(llm_polish, "get_finalized_history", lambda: [])
    monkeypatch.setattr("src.infra.user_lexicon.get_lexicon_user_message", lambda: None)
    monkeypatch.setattr(
        "src.polish.providers.litellm_provider.acompletion", _mock_acompletion
    )
    monkeypatch.setattr(
        _MockAsyncClient,
        "stream_lines",
        ['data: {"choices":[{"delta":{"content":"润色后文本"}}]}', "data: [DONE]"],
    )
    monkeypatch.setattr(_MockAsyncClient, "stream_error", None)
    monkeypatch.setattr(_MockAsyncClient, "sent_stream_json", None)
    context = llm_polish._prepare_polish_request_context(
        captured_textbox_context=captured, textbox_context_prepared=True
    )

    result = asyncio.run(llm_polish.polish_text("原文", prepared_context=context))
    assert result == "润色后文本"
    request = _MockAsyncClient.sent_stream_json
    assert request is not None
    messages = request["messages"]
    warning = {
        "role": "user",
        "content": (
            "# 关于标点符号的特殊警告\n\n"
            "检测到用户所在光标后存在现有的标点符号，"
            "这意味着你很有可能不需要在返回的内容当中插入标点。请仔细考虑。\n"
        ),
    }
    assert (warning in messages) == warn
    if warn:
        assert messages[-2] == warning
    assert messages[-1]["content"].startswith("# 待校对内容")


class _MockAsyncClient:
    created_count = 0
    closed_count = 0
    sent_json: dict | None = None
    sent_stream_json: dict | None = None
    stream_lines = [
        'data: {"choices":[{"delta":{"content":"润色"}}]}',
        'data: {"choices":[{"delta":{"content":"后文本"}}]}',
        "data: [DONE]",
    ]
    stream_status_code = 200
    stream_error = None
    post_response = httpx.Response(
        200,
        json={"choices": [{"message": {"content": "润色后文本"}}]},
    )

    def __init__(self, *args, **kwargs) -> None:
        _MockAsyncClient.created_count += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def aclose(self) -> None:
        _MockAsyncClient.closed_count += 1

    async def post(self, url, headers=None, json=None):
        _MockAsyncClient.sent_json = json
        return _MockAsyncClient.post_response

    def stream(self, method, url, headers=None, json=None):
        _MockAsyncClient.sent_stream_json = json
        return _MockStreamResponse(
            _MockAsyncClient.stream_status_code,
            _MockAsyncClient.stream_lines,
            _MockAsyncClient.stream_error,
        )


class _MockStreamResponse:
    def __init__(self, status_code, lines, error=None) -> None:
        self.status_code = status_code
        self._lines = lines
        self._error = error
        self.headers = {"content-type": "text/event-stream"}

    async def __aenter__(self):
        if self._error:
            raise self._error
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aiter_bytes(self):
        for line in self._lines:
            yield f"{line}\n\n".encode("utf-8")

    async def aiter_text(self):
        for line in self._lines:
            yield f"{line}\n\n"


class _MockLiteLLMStream:
    def __init__(self, lines, error=None) -> None:
        self._lines = iter(lines)
        self._error = error

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._error is not None:
            error = self._error
            self._error = None
            raise error
        while True:
            try:
                line = next(self._lines)
            except StopIteration as exc:
                raise StopAsyncIteration from exc
            data = line.removeprefix("data: ")
            if data == "[DONE]":
                raise StopAsyncIteration
            return json.loads(data)

    async def aclose(self) -> None:
        return None


async def _mock_acompletion(**kwargs):
    _MockAsyncClient.created_count += 1
    if kwargs["stream"]:
        _MockAsyncClient.sent_stream_json = kwargs
        return _MockLiteLLMStream(
            _MockAsyncClient.stream_lines,
            _MockAsyncClient.stream_error,
        )
    _MockAsyncClient.sent_json = kwargs
    return _MockAsyncClient.post_response.json()


class TextboxContextFormattingTest(unittest.TestCase):
    def test_remove_textbox_duplicate_prefix_strips_repeated_context_prefix(
        self,
    ) -> None:
        captured = TextBoxContext(
            text="这比我们一开始讨论的那锅稀汤",
            source="uia_text",
            caret_offset=4,
            selection_start=4,
            selection_end=4,
        )

        result = remove_textbox_duplicate_prefix(
            "这比我们一开始讨论的那锅稀汤好太多了。",
            captured,
        )

        self.assertEqual(result, "一开始讨论的那锅稀汤好太多了。")

    def test_remove_textbox_duplicate_prefix_leaves_non_overlapping_text(self) -> None:
        captured = TextBoxContext(
            text="这比我们",
            source="uia_text",
            caret_offset=4,
            selection_start=4,
            selection_end=4,
        )

        result = remove_textbox_duplicate_prefix("完全不同的回答", captured)

        self.assertEqual(result, "完全不同的回答")

    def test_inserts_caret_marker_at_offset(self) -> None:
        text, marker_offset = _insert_textbox_position_markers(
            "abcdef",
            caret_offset=3,
        )

        self.assertEqual(text, "abc<|caret|>def")
        self.assertEqual(marker_offset, 3)

    def test_inserts_selection_markers_and_caret_at_selection_end(self) -> None:
        text, marker_offset = _insert_textbox_position_markers(
            "abcdef",
            caret_offset=4,
            selection_start=2,
            selection_end=4,
        )

        self.assertEqual(
            text,
            "ab<|selection_start|>cd<|selection_end|><|caret|>ef",
        )
        self.assertEqual(marker_offset, len("ab<|selection_start|>cd<|selection_end|>"))

    def test_caret_aware_truncation_keeps_marker_near_center(self) -> None:
        captured = TextBoxContext(
            text=("A" * 200) + "BBBBBBBBBB" + ("C" * 200),
            source="uia_text",
            caret_offset=205,
            selection_start=205,
            selection_end=205,
        )

        with patch(
            "src.polish.llm_polish._cfg",
            return_value={"textbox_context": {"truncate_marker": "[...]"}},
        ):
            text, truncated = _format_textbox_context(captured, 120)

        self.assertTrue(truncated)
        self.assertLessEqual(len(text), 120)
        self.assertIn("<|caret|>", text)
        self.assertIn("BBBBB", text)
        self.assertIn("[...]", text)

    def test_caret_aware_truncation_respects_token_budget(self) -> None:
        captured = TextBoxContext(
            text=("一" * 800) + "光标附近主题" + ("二" * 800),
            source="uia_text",
            caret_offset=806,
            selection_start=806,
            selection_end=806,
        )

        with patch(
            "src.polish.llm_polish._cfg",
            return_value={"textbox_context": {"truncate_marker": "[...]"}},
        ):
            text, truncated = _format_textbox_context(captured, 2400, 120)

        self.assertTrue(truncated)
        self.assertLessEqual(_estimate_context_tokens(text), 120)
        self.assertIn("<|caret|>", text)
        self.assertIn("光标附近", text)

    def test_caret_at_start_adds_marker_before_text(self) -> None:
        captured = TextBoxContext(
            text="abcdef",
            source="uia_text",
            caret_offset=0,
            selection_start=0,
            selection_end=0,
        )

        text, truncated = _format_textbox_context(captured, 100)

        self.assertFalse(truncated)
        self.assertEqual(text, "<|caret|>abcdef")

    def test_missing_or_out_of_bounds_caret_uses_plain_context(self) -> None:
        for offset in (None, -1, 7):
            with self.subTest(offset=offset):
                captured = TextBoxContext(
                    text="abcdef", source="uia_text", caret_offset=offset
                )

                self.assertEqual(
                    _format_textbox_context(captured, 100), ("abcdef", False)
                )

    def test_plain_context_uses_reference_prompt_without_caret_language(self) -> None:
        with patch(
            "src.infra.user_lexicon.get_lexicon_user_message", return_value=None
        ):
            messages = _build_messages(
                "",
                "ASR",
                "abcdef",
                None,
                [],
                textbox_context_has_position=False,
            )

        textbox_message = messages[0]["content"]
        self.assertIn("当前文本框中的上下文片段", textbox_message)
        self.assertTrue(textbox_message.startswith("# 文本框上下文\n\n"))
        self.assertIn("仅供校对参考", textbox_message)
        self.assertNotIn("表示用户当前输入光标位置", textbox_message)

    def test_invisible_only_context_does_not_add_context_message(self) -> None:
        messages = _build_messages("", "ASR", "\u200b\ufeff", None, [])

        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0]["content"].startswith("# 待校对内容\n\nASR 原文"))

    def test_without_caret_uses_existing_head_tail_truncation(self) -> None:
        with patch(
            "src.polish.llm_polish._cfg",
            return_value={"textbox_context": {"truncate_marker": "[...]"}},
        ):
            text, truncated = _truncate_textbox_context("0123456789" * 10, 50)

        self.assertTrue(truncated)
        self.assertEqual(text, "0123456789012345[...]12345678901234567890123456789")

    def test_plain_truncation_respects_token_budget(self) -> None:
        with patch(
            "src.polish.llm_polish._cfg",
            return_value={"textbox_context": {"truncate_marker": "[...]"}},
        ):
            text, truncated = _truncate_textbox_context("测试" * 500, 2000, 80)

        self.assertTrue(truncated)
        self.assertLessEqual(_estimate_context_tokens(text), 80)

    def test_polish_request_disables_thinking(self) -> None:
        import asyncio

        from src.polish.llm_polish import polish_text

        _MockAsyncClient.sent_json = None
        _MockAsyncClient.sent_stream_json = None
        _MockAsyncClient.stream_lines = [
            'data: {"choices":[{"delta":{"content":"润色"}}]}',
            'data: {"choices":[{"delta":{"content":"后文本"}}]}',
            "data: [DONE]",
        ]
        _MockAsyncClient.stream_status_code = 200
        _MockAsyncClient.stream_error = None
        _MockAsyncClient.post_response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": "润色后文本"}}]},
        )
        cfg = {
            "enabled": True,
            "model": "openai/mimo-v2.5",
            "timeout": 1,
            "prompt": "",
            "textbox_context": {"enabled": False},
            "smart_quotes": {"enabled": False},
            "litellm": {
                "model_profiles": {
                    "openai/mimo-v2.5": {
                        "thinking_location": "extra_body",
                        "foreground": {
                            "reasoning_effort": None,
                            "extra_body": {"thinking": {"type": "disabled"}},
                        },
                    }
                }
            },
        }

        with (
            patch("src.polish.llm_polish._cfg", return_value=cfg),
            patch("src.polish.llm_polish._get_env") as get_env,
            patch(
                "src.polish.providers.litellm_provider.acompletion",
                _mock_acompletion,
            ),
            patch(
                "src.polish.llm_polish.get_recent_vision_context_summary",
                return_value=None,
            ),
            patch("src.polish.llm_polish.get_finalized_history", return_value=[]),
            patch("src.infra.user_lexicon.get_lexicon_user_message", return_value=None),
        ):
            get_env.side_effect = lambda name, default=None: {
                "LLM_POLISH_BASE_URL": "https://example.test",
                "LLM_POLISH_API_KEY": "test-key",
            }.get(name, default)

            result = asyncio.run(polish_text("原文"))

        self.assertEqual(result, "润色后文本")
        stream_json = _MockAsyncClient.sent_stream_json
        assert stream_json is not None
        self.assertIsNone(_MockAsyncClient.sent_json)
        self.assertTrue(stream_json.get("stream"))
        self.assertEqual(
            stream_json.get("extra_body"),
            {"thinking": {"type": "disabled"}},
        )

    def test_polish_text_keeps_duplicate_prefix_while_removal_is_disabled(self) -> None:
        import asyncio

        from src.polish.llm_polish import polish_text

        _MockAsyncClient.sent_json = None
        _MockAsyncClient.sent_stream_json = None
        _MockAsyncClient.stream_lines = [
            'data: {"choices":[{"delta":{"content":"这比我们"}}]}',
            'data: {"choices":[{"delta":{"content":"一开始讨论的那锅稀汤好太多了。"}}]}',
            "data: [DONE]",
        ]
        _MockAsyncClient.stream_status_code = 200
        _MockAsyncClient.stream_error = None
        cfg = {
            "enabled": True,
            "model": "openai/test-model",
            "timeout": 1,
            "prompt": "",
            "textbox_context": {"enabled": True, "max_chars": 200, "max_tokens": 200},
            "smart_quotes": {"enabled": False},
        }
        captured = TextBoxContext(
            text="这比我们",
            source="uia_text",
            caret_offset=4,
            selection_start=4,
            selection_end=4,
        )

        with (
            patch("src.polish.llm_polish._cfg", return_value=cfg),
            patch("src.polish.llm_polish._get_env") as get_env,
            patch(
                "src.polish.providers.litellm_provider.acompletion",
                _mock_acompletion,
            ),
            patch(
                "src.polish.llm_polish.get_recent_vision_context_summary",
                return_value=None,
            ),
            patch("src.polish.llm_polish.get_finalized_history", return_value=[]),
            patch(
                "src.polish.llm_polish._capture_textbox_context_sync",
                return_value=captured,
            ),
            patch("src.infra.user_lexicon.get_lexicon_user_message", return_value=None),
        ):
            get_env.side_effect = lambda name, default=None: {
                "LLM_POLISH_BASE_URL": "https://example.test",
                "LLM_POLISH_API_KEY": "test-key",
            }.get(name, default)

            result = asyncio.run(polish_text("一开始讨论的那锅稀汤好太多了。"))

        self.assertEqual(result, "这比我们一开始讨论的那锅稀汤好太多了。")

    def test_polish_stream_callbacks_receive_delta_and_accumulated_text(self) -> None:
        import asyncio

        from src.polish.llm_polish import polish_text

        _MockAsyncClient.sent_json = None
        _MockAsyncClient.sent_stream_json = None
        _MockAsyncClient.stream_lines = [
            'data: {"choices":[{"delta":{"content":"润色"}}]}',
            'data: {"choices":[{"delta":{"content":"后文本"}}]}',
            "data: [DONE]",
        ]
        _MockAsyncClient.stream_status_code = 200
        _MockAsyncClient.stream_error = None
        cfg = {
            "enabled": True,
            "model": "openai/test-model",
            "timeout": 1,
            "prompt": "",
            "textbox_context": {"enabled": False},
            "smart_quotes": {"enabled": False},
        }
        deltas = []
        accumulated = []

        with (
            patch("src.polish.llm_polish._cfg", return_value=cfg),
            patch("src.polish.llm_polish._get_env") as get_env,
            patch(
                "src.polish.providers.litellm_provider.acompletion",
                _mock_acompletion,
            ),
            patch(
                "src.polish.llm_polish.get_recent_vision_context_summary",
                return_value=None,
            ),
            patch("src.polish.llm_polish.get_finalized_history", return_value=[]),
            patch("src.infra.user_lexicon.get_lexicon_user_message", return_value=None),
        ):
            get_env.side_effect = lambda name, default=None: {
                "LLM_POLISH_BASE_URL": "https://example.test",
                "LLM_POLISH_API_KEY": "test-key",
            }.get(name, default)

            result = asyncio.run(
                polish_text(
                    "原文",
                    on_delta=deltas.append,
                    on_text=accumulated.append,
                )
            )

        self.assertEqual(result, "润色后文本")
        self.assertEqual(deltas, ["润色", "后文本"])
        self.assertEqual(accumulated, ["润色", "润色后文本"])

    def test_polish_falls_back_to_nonstream_when_stream_fails(self) -> None:
        import asyncio

        from src.polish.llm_polish import polish_text

        _MockAsyncClient.sent_json = None
        _MockAsyncClient.sent_stream_json = None
        _MockAsyncClient.stream_lines = []
        _MockAsyncClient.stream_status_code = 200
        _MockAsyncClient.stream_error = None
        _MockAsyncClient.post_response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": "回退文本"}}]},
        )
        cfg = {
            "enabled": True,
            "model": "openai/test-model",
            "timeout": 1,
            "prompt": "",
            "textbox_context": {"enabled": False},
            "smart_quotes": {"enabled": False},
        }

        with self.assertLogs("capswriter.polish.litellm", level="DEBUG") as captured:
            with (
                patch("src.polish.llm_polish._cfg", return_value=cfg),
                patch("src.polish.llm_polish._get_env") as get_env,
                patch(
                    "src.polish.providers.litellm_provider.acompletion",
                    _mock_acompletion,
                ),
                patch.object(
                    _MockAsyncClient,
                    "stream_error",
                    RuntimeError("stream closed unexpectedly"),
                ),
                patch(
                    "src.polish.llm_polish.get_recent_vision_context_summary",
                    return_value=None,
                ),
                patch("src.polish.llm_polish.get_finalized_history", return_value=[]),
                patch(
                    "src.infra.user_lexicon.get_lexicon_user_message",
                    return_value=None,
                ),
            ):
                get_env.side_effect = lambda name, default=None: {
                    "LLM_POLISH_BASE_URL": "https://example.test",
                    "LLM_POLISH_API_KEY": "test-key",
                }.get(name, default)

                result = asyncio.run(polish_text("原文"))

        self.assertEqual(result, "回退文本")
        stream_json = _MockAsyncClient.sent_stream_json
        fallback_json = _MockAsyncClient.sent_json
        assert stream_json is not None
        assert fallback_json is not None
        self.assertTrue(stream_json.get("stream"))
        self.assertFalse(fallback_json.get("stream"))
        events = [getattr(record, "diagnostic_event") for record in captured.records]
        self.assertEqual(
            events,
            [
                "polish.stream_failed",
                "polish.nonstream_fallback_started",
                "polish.nonstream_fallback_succeeded",
            ],
        )
        request_ids = {
            getattr(record, "diagnostic_fields")["request_id"]
            for record in captured.records
        }
        self.assertEqual(len(request_ids), 1)
        self.assertIn(
            "RuntimeError: stream closed unexpectedly",
            getattr(captured.records[0], "diagnostic_fields")["error_detail"],
        )
        self.assertIn("elapsed_ms", getattr(captured.records[0], "diagnostic_fields"))
        self.assertEqual(
            getattr(captured.records[-1], "diagnostic_fields")["status_code"], 200
        )
        self.assertEqual(getattr(captured.records[-1], "diagnostic_fields")["chars"], 4)

    def test_polish_stream_accepts_simple_delta_shape(self) -> None:
        import asyncio

        from src.polish.llm_polish import polish_text

        _MockAsyncClient.sent_json = None
        _MockAsyncClient.sent_stream_json = None
        _MockAsyncClient.stream_lines = [
            'data: {"choices":[{"delta":{"content":"片段"}}]}',
            'data: {"choices":[{"delta":{"content":"文本"}}]}',
            "data: [DONE]",
        ]
        _MockAsyncClient.stream_status_code = 200
        _MockAsyncClient.stream_error = None
        cfg = {
            "enabled": True,
            "model": "openai/test-model",
            "timeout": 1,
            "prompt": "",
            "textbox_context": {"enabled": False},
            "smart_quotes": {"enabled": False},
        }

        with (
            patch("src.polish.llm_polish._cfg", return_value=cfg),
            patch("src.polish.llm_polish._get_env") as get_env,
            patch(
                "src.polish.providers.litellm_provider.acompletion",
                _mock_acompletion,
            ),
            patch(
                "src.polish.llm_polish.get_recent_vision_context_summary",
                return_value=None,
            ),
            patch("src.polish.llm_polish.get_finalized_history", return_value=[]),
            patch("src.infra.user_lexicon.get_lexicon_user_message", return_value=None),
        ):
            get_env.side_effect = lambda name, default=None: {
                "LLM_POLISH_BASE_URL": "https://example.test",
                "LLM_POLISH_API_KEY": "test-key",
            }.get(name, default)

            result = asyncio.run(polish_text("原文"))

        self.assertEqual(result, "片段文本")

    def test_polish_stream_ignores_usage_only_chunk(self) -> None:
        import asyncio

        from src.polish.llm_polish import polish_text

        _MockAsyncClient.sent_json = None
        _MockAsyncClient.sent_stream_json = None
        _MockAsyncClient.stream_lines = [
            'data: {"choices":[{"delta":{"content":"润色后文本"}}]}',
            (
                'data: {"id":"chunk-id","object":"chat.completion.chunk",'
                '"choices":[],"usage":{"total_tokens":123}}'
            ),
            "data: [DONE]",
        ]
        _MockAsyncClient.stream_status_code = 200
        _MockAsyncClient.stream_error = None
        cfg = {
            "enabled": True,
            "model": "openai/test-model",
            "timeout": 1,
            "prompt": "",
            "textbox_context": {"enabled": False},
            "smart_quotes": {"enabled": False},
        }

        with (
            patch("src.polish.llm_polish._cfg", return_value=cfg),
            patch("src.polish.llm_polish._get_env") as get_env,
            patch(
                "src.polish.providers.litellm_provider.acompletion",
                _mock_acompletion,
            ),
            patch(
                "src.polish.llm_polish.get_recent_vision_context_summary",
                return_value=None,
            ),
            patch("src.polish.llm_polish.get_finalized_history", return_value=[]),
            patch("src.infra.user_lexicon.get_lexicon_user_message", return_value=None),
        ):
            get_env.side_effect = lambda name, default=None: {
                "LLM_POLISH_BASE_URL": "https://example.test",
                "LLM_POLISH_API_KEY": "test-key",
            }.get(name, default)

            result = asyncio.run(polish_text("原文"))

        self.assertEqual(result, "润色后文本")

    def test_polish_reuses_http_client_between_requests(self) -> None:
        import asyncio

        from src.polish.llm_polish import close_polish_http_client, polish_text

        asyncio.run(close_polish_http_client())

        async def run_case() -> tuple[str, str]:
            first = await polish_text("原文一")
            second = await polish_text("原文二")
            await close_polish_http_client()
            return first, second

        _MockAsyncClient.created_count = 0
        _MockAsyncClient.closed_count = 0
        _MockAsyncClient.sent_json = None
        _MockAsyncClient.sent_stream_json = None
        _MockAsyncClient.stream_lines = [
            'data: {"choices":[{"delta":{"content":"润色后文本"}}]}',
            "data: [DONE]",
        ]
        _MockAsyncClient.stream_status_code = 200
        _MockAsyncClient.stream_error = None
        cfg = {
            "enabled": True,
            "model": "openai/test-model",
            "timeout": 1,
            "prompt": "",
            "textbox_context": {"enabled": False},
            "smart_quotes": {"enabled": False},
        }

        with (
            patch("src.polish.llm_polish._cfg", return_value=cfg),
            patch("src.polish.llm_polish._get_env") as get_env,
            patch(
                "src.polish.providers.litellm_provider.acompletion",
                _mock_acompletion,
            ),
            patch(
                "src.polish.llm_polish.get_recent_vision_context_summary",
                return_value=None,
            ),
            patch("src.polish.llm_polish.get_finalized_history", return_value=[]),
            patch("src.infra.user_lexicon.get_lexicon_user_message", return_value=None),
        ):
            get_env.side_effect = lambda name, default=None: {
                "LLM_POLISH_BASE_URL": "https://example.test",
                "LLM_POLISH_API_KEY": "test-key",
            }.get(name, default)

            first, second = asyncio.run(run_case())

        self.assertEqual(first, "润色后文本")
        self.assertEqual(second, "润色后文本")
        self.assertEqual(_MockAsyncClient.created_count, 2)
        self.assertEqual(_MockAsyncClient.closed_count, 0)


if __name__ == "__main__":
    unittest.main()
