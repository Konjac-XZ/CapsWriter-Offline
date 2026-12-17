import asyncio
import time
from typing import Any, cast

import pytest

from src.infra.cosmic import Cosmic
from src.pipeline import final_text
from src.pipeline import recv_result as pipeline
from src.pipeline.dictation import LastResult
from src.provider.domain import (
    CancellationReason,
    FailureCategory,
    FailureCode,
    RevisionStability,
    TranscriptionFailure,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.transcribe.events import (
    RecordingMode,
    TranscriptionCancelledEvent,
    TranscriptionEmptyEvent,
    TranscriptionFailureEvent,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)
from src.tsf_ipc.protocol import CompositionStyle


class OneEventThenStopQueue:
    def __init__(self, event):
        self.event = event
        self.read = False

    async def get(self):
        if self.read:
            raise asyncio.CancelledError
        self.read = True
        return self.event

    def task_done(self):
        pass


class FakeBridge:
    def __init__(self, *, begin=True, commit=True, cancel=True):
        self.begin_result = begin
        self.commit_result = commit
        self.cancel_result = cancel
        self.owned: str | None = None
        self.revisions = []
        self.commits = []
        self.cancels = []

    async def begin_or_revise(self, task_id, text, style):
        self.revisions.append((task_id, text, style))
        if self.begin_result:
            self.owned = task_id
        return self.begin_result

    def owns_task(self, task_id):
        return self.owned == task_id

    async def commit(self, task_id, text, *, cancelled=None):
        self.commits.append((task_id, text))
        if self.commit_result:
            self.owned = None
        return self.commit_result

    async def cancel(self, task_id):
        self.cancels.append(task_id)
        if self.cancel_result:
            self.owned = None
        return self.cancel_result

    def can_fallback_to_foreground(self, task_id):
        return True

    def release_input_target(self, task_id):
        pass

    def get_tracked_text(self, session_id):
        return None

    def take_failed_termination_rollback(self, _task_id):
        return False

    def take_committed_session_id(self, _task_id):
        return None


def _run_one(monkeypatch, event, bridge, *, metrics=None):
    Cosmic.queue_out = cast(Any, OneEventThenStopQueue(event))
    job = Cosmic.dictation.claim(
        getattr(event, "recording_mode", RecordingMode.POLISH), task_id=event.task_id
    )
    assert job is not None
    job.start_recognition()
    Cosmic.dictation.finish_sender(job)
    if metrics:
        Cosmic.dictation.latest = LastResult(metrics=metrics)
    monkeypatch.setattr(pipeline, "get_tsf_speech_tip_bridge", lambda: bridge)
    with __import__("pytest").raises(asyncio.CancelledError):
        asyncio.run(pipeline.recv_result())


def test_revision_only_updates_tsf_composition(monkeypatch):
    bridge = FakeBridge(begin=False)
    typed = []
    monkeypatch.setattr(pipeline, "type_result", lambda text: typed.append(text))
    monkeypatch.setattr(final_text, "apply_regex_replacements", pytest.fail)
    _run_one(
        monkeypatch,
        TranscriptionRevisionEvent(
            task_id="task",
            revision=TranscriptionRevision("partial", RevisionStability.REVISABLE),
        ),
        bridge,
    )
    assert bridge.revisions and typed == []


def test_failure_cancels_composition_and_has_no_delivery_side_effects(monkeypatch):
    now = time.time()
    bridge = FakeBridge()
    bridge.owned = "task"
    typed = []
    history = []
    monkeypatch.setattr(pipeline, "type_result", lambda text: typed.append(text))
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *args, **kwargs: history.append(args)
    )
    previous_metrics = {
        "transcription_speed_ratio": 2.0,
        "transcription_ttft_ms": 300.0,
        "polish_elapsed_ms": 700.0,
        "polish_ttft_ms": 200.0,
    }
    _run_one(
        monkeypatch,
        TranscriptionFailureEvent(
            task_id="task",
            timing=TranscriptionTiming(now, now, now),
            failure=TranscriptionFailure.create(
                FailureCategory.CONNECTION,
                FailureCode.CONNECT_FAILED,
                "服务暂时不可用",
                retryable=True,
            ),
        ),
        bridge,
        metrics=previous_metrics,
    )
    assert bridge.cancels == ["task"]
    assert typed == [] and history == []
    assert Cosmic.dictation.latest.metrics == previous_metrics


def test_empty_cancels_composition_without_paste(monkeypatch):
    now = time.time()
    bridge = FakeBridge()
    bridge.owned = "task"
    typed = []
    monkeypatch.setattr(pipeline, "type_result", lambda text: typed.append(text))
    _run_one(
        monkeypatch,
        TranscriptionEmptyEvent(
            task_id="task", timing=TranscriptionTiming(now, now, now)
        ),
        bridge,
    )
    assert bridge.cancels == ["task"] and typed == []


def test_cancelled_hides_task_without_provider_failure(monkeypatch):
    now = time.time()
    bridge = FakeBridge()
    failures = []
    monkeypatch.setattr(
        pipeline,
        "gui_event",
        lambda kind, **fields: (
            failures.append(kind) if kind == "transcription_failure" else None
        ),
    )
    _run_one(
        monkeypatch,
        TranscriptionCancelledEvent(
            task_id="task",
            timing=TranscriptionTiming(now, None, now),
            reason=CancellationReason.USER_ABORT,
        ),
        bridge,
    )
    assert failures == []


@pytest.mark.parametrize("change_during_copy", [False, True])
def test_target_change_holds_final_without_paste(monkeypatch, change_during_copy):
    from src.pipeline import type_result as output

    bridge = FakeBridge()
    released, copied, sent = [], [], []
    monkeypatch.setattr(
        bridge,
        "can_fallback_to_foreground",
        lambda _: change_during_copy and not copied,
        raising=False,
    )
    monkeypatch.setattr(bridge, "release_input_target", released.append, raising=False)
    monkeypatch.setattr(final_text, "should_polish_text", lambda _: False)
    monkeypatch.setattr(pipeline.Config, "paste", True)
    monkeypatch.setattr(pipeline.clipman, "init", lambda: None)
    monkeypatch.setattr(pipeline.clipman, "get", lambda: "old")
    monkeypatch.setattr(pipeline.clipman, "set", copied.append)
    monkeypatch.setattr(output.keyboard, "send", sent.append)
    monkeypatch.setattr(pipeline, "record_input_characters", pytest.fail)
    monkeypatch.setattr(pipeline, "record_finalized_text", pytest.fail)
    now = time.time()
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="result",
        ),
        bridge,
    )
    assert released == ["task"]
    assert not sent and copied[-1] == Cosmic.dictation.latest.text == "result"


def test_auxiliary_failures_do_not_stop_next_delivery(monkeypatch, tmp_path):
    from src.keyboard import play_music

    bridge = FakeBridge()
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise OSError("storage unavailable")

    monkeypatch.setattr(final_text, "should_polish_text", lambda _: False)
    monkeypatch.setattr(pipeline.Config, "save_audio", True)
    monkeypatch.setattr(pipeline.Config, "save_markdown", True)
    for name in (
        "rename_audio",
        "write_md",
        "record_input_characters",
        "record_finalized_text",
    ):
        monkeypatch.setattr(pipeline, name, fail)
    monkeypatch.setattr(play_music, "play_completion_sound", fail)
    monkeypatch.setattr(pipeline, "get_tsf_speech_tip_bridge", lambda: bridge)
    now = time.time()

    async def run():
        queue = asyncio.Queue()
        Cosmic.queue_out = queue
        consumer = asyncio.create_task(pipeline.recv_result())
        try:
            for task_id in ("first", "second"):
                job = Cosmic.dictation.claim(RecordingMode.POLISH, task_id=task_id)
                assert job
                job.saved_audio_path = tmp_path / f"{task_id}.wav"
                job.start_recognition()
                Cosmic.dictation.finish_sender(job)
                queue.put_nowait(
                    TranscriptionRevisionEvent(
                        task_id=task_id,
                        revision=TranscriptionRevision(
                            "draft", RevisionStability.REVISABLE
                        ),
                    )
                )
                queue.put_nowait(
                    TranscriptionFinalEvent(
                        task_id=task_id,
                        timing=TranscriptionTiming(now - 1, now, now),
                        text=task_id,
                    )
                )
                await asyncio.wait_for(queue.join(), timeout=2)
        finally:
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer

    asyncio.run(run())
    assert bridge.commits == [("first", "first"), ("second", "second")]
    assert len(calls) == 10


def test_rename_audio_removes_control_characters(monkeypatch, tmp_path):
    source = tmp_path / "audio.wav"
    source.write_bytes(b"audio")
    monkeypatch.setattr(pipeline.Config, "audio_name_len", 30)
    renamed = pipeline.rename_audio(source, "a\nb\tc\r\nd\x00e", time.time())
    assert renamed is not None and renamed.name.endswith("a b c d e.wav")
    assert renamed.read_bytes() == b"audio"


def test_final_commit_gates_history_stats_and_completion_sound(monkeypatch):
    now = time.time()
    bridge = FakeBridge()
    bridge.owned = "task"
    recorded: list[Any] = []
    stats: list[dict[str, Any]] = []
    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: False)
    monkeypatch.setattr(
        pipeline,
        "record_input_characters",
        lambda *_args, **kwargs: stats.append(kwargs) or 3,
    )
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *args, **kwargs: recorded.append(args)
    )
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    import src.keyboard.play_music as play_music

    played = []
    monkeypatch.setattr(
        play_music, "play_completion_sound", lambda: played.append(True)
    )
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="final text",
            audio_duration_seconds=6.0,
            submitted_audio_duration_seconds=1.0,
        ),
        bridge,
    )
    assert bridge.commits == [("task", "final text")]
    assert recorded and played == [True]
    assert stats[0]["audio_duration_seconds"] == 6.0
    assert stats[0]["submitted_audio_duration_seconds"] == 1.0


@pytest.mark.parametrize("failure", [False, True])
def test_translation_follows_polish_and_records_only_polished_fallback(
    monkeypatch, failure: bool
):
    now = time.time()
    bridge = FakeBridge()
    bridge.owned = "task"
    history = []
    stages = []
    overlay_events = []
    records = []

    def capture_log(_logger, level, event, message, **fields):
        records.append((level, event, message, fields))
        return event

    monkeypatch.setattr(final_text, "log_event", capture_log)
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *args, **kwargs: history.append(args)
    )
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        final_text, "apply_regex_replacements", lambda text, *, stage: text
    )
    monkeypatch.setattr(final_text.pangu, "spacing_text", lambda text: text)
    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(
        pipeline,
        "_emit_status_overlay",
        lambda action, state=None: overlay_events.append((action, state)),
    )
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    monkeypatch.setattr("src.keyboard.play_music.play_completion_sound", lambda: None)

    async def polish(_text, **kwargs):
        stages.append("polish")
        kwargs["on_request_context"](
            type(
                "RequestContext",
                (),
                {
                    "textbox_context": None,
                    "history": [],
                    "strip_trailing_sentence_punctuation": True,
                },
            )()
        )
        kwargs["on_request_ready"]()
        await kwargs["on_text"]("润色标题？！")
        return "润色标题？！"

    async def translate(source, *, on_text):
        assert any(
            level == "INFO"
            and event == "polish.result"
            and message == f"润色结果：{source}"
            for level, event, message, _fields in records
        )
        stages.append(("translate", source))
        await on_text("English！")
        if failure:
            raise RuntimeError("provider failed")
        return " English！ "

    monkeypatch.setattr(final_text, "polish_text", polish)
    monkeypatch.setattr(final_text, "translate_text", translate)
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="你好",
            recording_mode=RecordingMode.TRANSLATE,
        ),
        bridge,
    )
    assert stages == ["polish", ("translate", "润色标题")]
    assert bridge.commits == [("task", "润色标题" if failure else "English")]
    assert history == ([("润色标题", None)] if failure else [])
    result_records = [
        (level, event, message, fields)
        for level, event, message, fields in records
        if event in {"polish.result", "translation.result"}
    ]
    assert [(level, event, message) for level, event, message, _ in result_records] == [
        ("INFO", "polish.result", "润色结果：润色标题"),
        *([] if failure else [("INFO", "translation.result", "翻译结果：English")]),
    ]
    assert result_records[0][3]["task_id"] == "task"
    assert result_records[0][3]["chars"] == len("润色标题")
    assert bridge.revisions[0][2] is CompositionStyle.TRANSCRIPTION
    assert ("task", "润色标题", CompositionStyle.POLISHING) in bridge.revisions
    assert ("task", "English！", CompositionStyle.POLISHING) in bridge.revisions
    assert Cosmic.dictation.latest.metrics["polish_elapsed_ms"] is not None
    assert Cosmic.dictation.latest.metrics["translation_elapsed_ms"] is not None
    assert overlay_events == [
        ("show", "polishing"),
        ("show", "translating"),
        ("hide", None),
    ]


@pytest.mark.parametrize("polish_failed", [False, True])
def test_translation_uses_cleaned_asr_without_successful_polishing(
    monkeypatch, polish_failed: bool
):
    now = time.time()
    bridge = FakeBridge()
    source = []
    records = []
    monkeypatch.setattr(
        final_text,
        "log_event",
        lambda _logger, level, event, message, **_fields: records.append(
            (level, event, message)
        ),
    )
    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: polish_failed)

    async def polish(_text, **_kwargs):
        raise RuntimeError("polishing provider failed")

    monkeypatch.setattr(final_text, "polish_text", polish)

    def replace_asr(text, *, stage):
        assert (text, stage) == ("raw source", "asr")
        return "cleaned source"

    monkeypatch.setattr(final_text, "apply_regex_replacements", replace_asr)
    monkeypatch.setattr(final_text.pangu, "spacing_text", lambda text: text)
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("src.keyboard.play_music.play_completion_sound", lambda: None)

    async def translate(text, *, on_text):
        source.append(text)
        await on_text("translated")
        return "translated"

    monkeypatch.setattr(final_text, "translate_text", translate)
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="raw source",
            recording_mode=RecordingMode.TRANSLATE,
        ),
        bridge,
    )
    assert source == ["cleaned source"]
    assert bridge.commits == [("task", "translated")]
    assert ("INFO", "translation.result", "翻译结果：translated") in records
    assert not any(event == "polish.result" for _level, event, _message in records)


@pytest.mark.parametrize("truncated", [True, False])
def test_unchanged_polish_and_truncated_fallback_have_distinct_status(
    monkeypatch, truncated
):
    from src.polish import llm_polish
    from src.polish.providers import litellm_provider
    from tests.test_polish_postprocessors import _request_context

    context = _request_context()
    bridge = FakeBridge()
    records = {}
    text = "完整原文"

    async def prepare():
        return context

    async def complete(**kwargs):
        content = "部分" if truncated else text
        reason = "length" if truncated else "stop"
        if not kwargs["stream"]:
            return {
                "choices": [{"message": {"content": content}, "finish_reason": reason}]
            }

        async def stream():
            yield {"choices": [{"delta": {"content": content}}]}
            yield {"choices": [{"delta": {}, "finish_reason": reason}]}

        return stream()

    monkeypatch.setattr(llm_polish, "_cfg", lambda: context.cfg)
    monkeypatch.setattr(llm_polish, "prefetch_polish_request_context", prepare)
    monkeypatch.setattr(litellm_provider, "acompletion", complete)
    monkeypatch.setattr(
        final_text,
        "log_event",
        lambda _l, _level, event, _m, **kw: records.update({event: kw}),
    )
    monkeypatch.setattr(pipeline, "record_input_characters", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "record_finalized_text", lambda *a, **kw: None)
    monkeypatch.setattr("src.keyboard.play_music.play_completion_sound", lambda: None)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    now = time.time()
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text=text,
        ),
        bridge,
    )
    assert bridge.commits == [("task", text)]
    if truncated:
        assert "polish.result" not in records
        assert records["transcription.final_text"]["polish_succeeded"] is False
    else:
        assert records["polish.result"]["polish_succeeded"] is True


def test_final_output_constraint_removes_only_sentence_end_punctuation():
    apply = final_text._apply_final_output_constraints

    assert apply("标题？！  ", strip_trailing_sentence_punctuation=True) == "标题"
    assert apply("标题……", strip_trailing_sentence_punctuation=True) == "标题"
    assert apply("标题：", strip_trailing_sentence_punctuation=True) == "标题："
    assert apply("“标题”", strip_trailing_sentence_punctuation=True) == "“标题”"
    assert apply("标题。", strip_trailing_sentence_punctuation=False) == "标题。"


@pytest.mark.parametrize("provider_failed", [False, True])
def test_context_rule_guards_success_and_provider_fallback(
    monkeypatch, provider_failed
):
    now = time.time()
    bridge = FakeBridge()

    async def fake_polish(text, **kwargs):
        context = type(
            "RequestContext",
            (),
            {
                "textbox_context": None,
                "history": [],
                "strip_trailing_sentence_punctuation": True,
            },
        )()
        kwargs["on_request_context"](context)
        if provider_failed:
            raise RuntimeError("provider unavailable")
        return "润色标题？！"

    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(final_text, "polish_text", fake_polish)
    monkeypatch.setattr(
        final_text, "apply_regex_replacements", lambda text, *, stage: text
    )
    monkeypatch.setattr(final_text.pangu, "spacing_text", lambda text: text)
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    monkeypatch.setattr("src.keyboard.play_music.play_completion_sound", lambda: None)

    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="ASR 标题。",
        ),
        bridge,
    )

    expected = "ASR 标题" if provider_failed else "润色标题"
    assert bridge.commits == [("task", expected)]
    assert Cosmic.dictation.latest.text == expected


@pytest.mark.parametrize("empty_stage", ["asr", "polish", "constraint"])
def test_empty_final_output_is_cancelled_without_side_effects(monkeypatch, empty_stage):
    now = time.time()
    bridge = FakeBridge()
    recorded = []
    played = []
    polished = []

    async def fake_polish(_text, **kwargs):
        polished.append(1)
        if empty_stage == "polish":
            return ""
        context = type(
            "RequestContext",
            (),
            {
                "textbox_context": None,
                "history": [],
                "strip_trailing_sentence_punctuation": True,
            },
        )()
        kwargs["on_request_context"](context)
        return "？！"

    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(final_text, "polish_text", fake_polish)
    monkeypatch.setattr(
        final_text,
        "apply_regex_replacements",
        lambda text, *, stage: "" if empty_stage == "asr" else text,
    )
    monkeypatch.setattr(final_text.pangu, "spacing_text", lambda text: text)
    monkeypatch.setattr(
        pipeline,
        "record_input_characters",
        lambda *_args, **_kwargs: recorded.append(1),
    )
    monkeypatch.setattr(
        pipeline,
        "record_finalized_text",
        lambda *_args, **_kwargs: recorded.append(1),
    )
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    monkeypatch.setattr(
        "src.keyboard.play_music.play_completion_sound", lambda: played.append(1)
    )

    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task-empty",
            timing=TranscriptionTiming(now - 1, now, now),
            text="ASR。",
        ),
        bridge,
    )

    assert polished == ([] if empty_stage == "asr" else [1])
    assert bridge.commits == []
    assert bridge.cancels == ["task-empty"]
    assert recorded == [] and played == []
    assert Cosmic.dictation.latest.text == ""


def test_final_emits_user_visible_asr_polish_and_timing_timeline(monkeypatch):
    now = time.time()
    bridge = FakeBridge()
    bridge.owned = "task"
    records: list[tuple[str, str, str, dict[str, Any]]] = []
    finalized_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def fake_polish(_text, **kwargs):
        context = type(
            "RequestContext",
            (),
            {
                "textbox_context": "前文<|caret|>后文",
                "history": ["更早上屏", "最近上屏"],
                "strip_trailing_sentence_punctuation": False,
            },
        )()
        kwargs["on_request_context"](context)
        kwargs["on_request_ready"]()
        await kwargs["on_text"]("润色后的文本")
        return "润色后的文本"

    def capture_log(_logger, level, event, message, **fields):
        records.append((level, event, message, fields))
        return event

    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(final_text, "polish_text", fake_polish)
    monkeypatch.setattr(final_text, "log_event", capture_log)
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: 3
    )
    monkeypatch.setattr(
        pipeline,
        "record_finalized_text",
        lambda *args, **kwargs: finalized_calls.append((args, kwargs)),
    )
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    import src.keyboard.play_music as play_music

    monkeypatch.setattr(play_music, "play_completion_sound", lambda: None)
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 2.0, now - 0.4, now - 0.2),
            recording_stopped_at=now - 0.5,
            audio_duration_seconds=1.2,
            first_text_at=now - 0.3,
            text="ASR 原始文本",
        ),
        bridge,
    )

    info_records = [record for record in records if record[0] == "INFO"]
    assert [event for _, event, _message, _fields in info_records] == [
        "transcription.asr_result",
        "polish.result",
        "transcription.total_elapsed",
    ]
    assert info_records[0][2] == "ASR 原文：ASR 原始文本"
    assert info_records[1][2] == "润色结果：润色后的文本"
    timing = next(
        fields
        for _, event, _message, fields in info_records
        if event == "transcription.total_elapsed"
    )
    assert timing["asr_elapsed_ms"] == 300.0
    assert timing["total_elapsed_ms"] >= timing["asr_elapsed_ms"]
    assert Cosmic.dictation.latest.metrics["transcription_speed_ratio"] == 6.0
    assert Cosmic.dictation.latest.metrics["transcription_ttft_ms"] == 100.0
    polish_elapsed_ms = Cosmic.dictation.latest.metrics["polish_elapsed_ms"]
    polish_ttft_ms = Cosmic.dictation.latest.metrics["polish_ttft_ms"]
    assert polish_elapsed_ms is not None
    assert polish_ttft_ms is not None
    assert polish_ttft_ms <= polish_elapsed_ms
    assert info_records[-1][2].startswith("总耗时：")
    assert finalized_calls[0][1]["polish_textbox_context"] == "前文<|caret|>后文"
    assert finalized_calls[0][1]["polish_history_context"] == [
        "更早上屏",
        "最近上屏",
    ]


def test_polish_without_streamed_text_has_no_ttft(monkeypatch):
    now = time.time()
    bridge = FakeBridge()

    async def fake_polish(_text, **kwargs):
        kwargs["on_request_ready"]()
        return "润色完成"

    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(final_text, "polish_text", fake_polish)
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    monkeypatch.setattr("src.keyboard.play_music.play_completion_sound", lambda: None)

    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="ASR 原文",
        ),
        bridge,
    )

    assert Cosmic.dictation.latest.metrics["polish_elapsed_ms"] is not None
    assert Cosmic.dictation.latest.metrics["polish_ttft_ms"] is None


def test_polish_streams_cumulative_revisions_before_final_commit(monkeypatch):
    now = time.time()
    overlay_events = []

    class OrderedBridge(FakeBridge):
        def __init__(self):
            super().__init__()
            self.order = []

        async def begin_or_revise(self, task_id, text, style):
            self.order.append(("revision", text, style))
            return await super().begin_or_revise(task_id, text, style)

        async def commit(self, task_id, text, *, cancelled=None):
            self.order.append(("commit", text))
            return await super().commit(task_id, text)

    bridge = OrderedBridge()

    async def fake_polish(
        text,
        *,
        on_text=None,
        on_symbol_retrieval_start=None,
        on_request_ready=None,
        **_kwargs,
    ):
        assert on_text is not None
        assert on_symbol_retrieval_start is not None
        assert on_request_ready is not None
        assert text == "替换后的 ASR 原文"
        assert overlay_events == []
        on_symbol_retrieval_start()
        on_request_ready()
        await on_text("润")
        await on_text("润色中")
        await on_text("润色完成")
        return "润色完成（后处理）"

    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(final_text, "polish_text", fake_polish)
    monkeypatch.setattr(
        pipeline,
        "_emit_status_overlay",
        lambda action, state=None: overlay_events.append((action, state)),
    )
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *_args, **_kwargs: None
    )

    def replace_asr(text, *, stage):
        assert (text, stage) == ("最终 ASR 原文", "asr")
        return "替换后的 ASR 原文"

    monkeypatch.setattr(final_text, "apply_regex_replacements", replace_asr)
    monkeypatch.setattr(final_text.pangu, "spacing_text", lambda text: text)
    monkeypatch.setattr(pipeline.Config, "save_audio", False)
    monkeypatch.setattr(pipeline.Config, "save_markdown", False)
    monkeypatch.setattr("src.keyboard.play_music.play_completion_sound", lambda: None)

    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task-polish-stream",
            timing=TranscriptionTiming(now - 1, now, now),
            text="最终 ASR 原文",
        ),
        bridge,
    )

    assert bridge.order[0] == (
        "revision",
        "替换后的 ASR 原文",
        CompositionStyle.TRANSCRIPTION,
    )
    polishing = [
        item
        for item in bridge.order
        if item[0] == "revision" and item[2] == CompositionStyle.POLISHING
    ]
    assert polishing == [
        ("revision", "润", CompositionStyle.POLISHING),
        ("revision", "润色完成", CompositionStyle.POLISHING),
    ]
    assert bridge.order[-1] == ("commit", "润色完成（后处理）")
    assert overlay_events == [
        ("show", "retrieving"),
        ("show", "polishing"),
        ("hide", None),
    ]
    assert Cosmic.dictation.current is None


def test_abandon_during_polish_cancels_revision_stream_and_composition(monkeypatch):
    now = time.time()
    bridge = FakeBridge()

    async def fake_polish(_text, *, on_text=None, **_kwargs):
        assert on_text is not None
        await on_text("部分润色")
        job = Cosmic.dictation.current
        assert job is not None and job.task_id == "task-polish-cancel"
        job.request_cancel()
        raise asyncio.CancelledError

    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(final_text, "polish_text", fake_polish)

    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task-polish-cancel",
            timing=TranscriptionTiming(now - 1, now, now),
            text="最终 ASR 原文",
        ),
        bridge,
    )

    assert bridge.cancels == ["task-polish-cancel"]
    assert bridge.commits == []
    assert Cosmic.dictation.current is None


def test_abandon_during_translation_cancels_composition(monkeypatch):
    now = time.time()
    bridge = FakeBridge()

    async def fake_polish(_text, **_kwargs):
        return "polished source"

    async def fake_translate(_text, *, on_text):
        await on_text("partial translation")
        job = Cosmic.dictation.current
        assert job is not None and job.task_id == "task-translation-cancel"
        job.request_cancel()
        raise asyncio.CancelledError

    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(final_text, "polish_text", fake_polish)
    monkeypatch.setattr(final_text, "translate_text", fake_translate)

    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task-translation-cancel",
            timing=TranscriptionTiming(now - 1, now, now),
            text="raw source",
            recording_mode=RecordingMode.TRANSLATE,
        ),
        bridge,
    )

    assert bridge.cancels == ["task-translation-cancel"]
    assert bridge.commits == []
    assert Cosmic.dictation.current is None


def test_unconfirmed_rollback_suppresses_final_paste_and_history(monkeypatch):
    now = time.time()
    bridge = FakeBridge(commit=False, cancel=False)
    bridge.owned = "task"
    typed = []
    recorded = []
    copied = []
    monkeypatch.setattr(pipeline.clipman, "init", lambda: None)
    monkeypatch.setattr(pipeline.clipman, "set", copied.append)

    async def fake_type(text):
        typed.append(text)

    monkeypatch.setattr(pipeline, "type_result", fake_type)
    monkeypatch.setattr(final_text, "should_polish_text", lambda _text: False)
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *args, **kwargs: recorded.append(args)
    )
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="final text",
        ),
        bridge,
    )
    assert typed == [] and recorded == []
    assert copied == ["final text"]
    assert Cosmic.dictation.latest.text == "final text"


@pytest.mark.parametrize("translate", [False, True])
@pytest.mark.parametrize("delivery_failure", ["cancel", "termination", "paste"])
@pytest.mark.parametrize("clipboard_failure", [False, True])
def test_failed_delivery_copies_completed_result_without_insertion(
    monkeypatch, translate, delivery_failure, clipboard_failure
):
    now = time.time()
    bridge = FakeBridge(commit=False, cancel=False)
    if delivery_failure == "cancel":
        bridge.owned = "task"
    elif delivery_failure == "termination":
        monkeypatch.setattr(bridge, "take_failed_termination_rollback", lambda _: True)
    monkeypatch.setattr(bridge, "begin_result", False)
    copied = []
    initialized = []
    gui_logs = []
    side_effects = []

    async def polish(_text, **kwargs):
        await kwargs["on_text"]("partial polish")
        return "completed polish"

    async def translation(_text, *, on_text):
        await on_text("partial translation")
        return " completed translation "

    async def paste(_text, *, allow_input):
        assert allow_input()
        assert delivery_failure == "paste"
        raise RuntimeError("paste failed")

    def copy(text):
        if clipboard_failure:
            raise RuntimeError("clipboard unavailable")
        copied.append(text)

    monkeypatch.setattr(final_text, "should_polish_text", lambda _: True)
    monkeypatch.setattr(final_text, "polish_text", polish)
    monkeypatch.setattr(final_text, "translate_text", translation)
    monkeypatch.setattr(pipeline, "type_result", paste)
    monkeypatch.setattr(pipeline.clipman, "init", lambda: initialized.append(True))
    monkeypatch.setattr(pipeline.clipman, "set", copy)
    monkeypatch.setattr(pipeline.Config, "restore_clipboard_after_paste", True)
    monkeypatch.setattr(
        pipeline,
        "gui_log_event",
        lambda *args, **kwargs: gui_logs.append((args, kwargs)),
    )
    for name in (
        "record_finalized_text",
        "record_input_characters",
        "write_md",
        "rename_audio",
    ):
        monkeypatch.setattr(
            pipeline, name, lambda *args, **kwargs: side_effects.append(args)
        )
    monkeypatch.setattr(
        "src.keyboard.play_music.play_completion_sound",
        lambda: side_effects.append("sound"),
    )
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            timing=TranscriptionTiming(now - 1, now, now),
            text="raw ASR",
            recording_mode=RecordingMode.TRANSLATE
            if translate
            else RecordingMode.POLISH,
        ),
        bridge,
    )
    expected = "completed translation" if translate else "completed polish"
    assert Cosmic.dictation.latest.text == expected
    assert initialized == [True]
    assert copied == ([] if clipboard_failure else [expected])
    assert side_effects == []
    assert gui_logs[-1][1]["clipboard_copied"] is not clipboard_failure
    assert gui_logs[-1][0][2].endswith(
        "复制最终结果到剪贴板失败" if clipboard_failure else "最终结果已复制到剪贴板"
    )
