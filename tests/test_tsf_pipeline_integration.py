import asyncio
import time
from typing import Any, cast

from src.infra.cosmic import Cosmic
from src.pipeline import recv_result as pipeline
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
    TranscriptionCancelledEvent,
    TranscriptionEmptyEvent,
    TranscriptionFailureEvent,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)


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

    async def commit(self, task_id, text):
        self.commits.append((task_id, text))
        if self.commit_result:
            self.owned = None
        return self.commit_result

    async def cancel(self, task_id):
        self.cancels.append(task_id)
        if self.cancel_result:
            self.owned = None
        return self.cancel_result

    def take_failed_termination_rollback(self, _task_id):
        return False

    def take_committed_session_id(self, _task_id):
        return None


def _run_one(monkeypatch, event, bridge):
    Cosmic.queue_out = cast(Any, OneEventThenStopQueue(event))
    Cosmic.active_task_id = None
    monkeypatch.setattr(pipeline, "get_tsf_speech_tip_bridge", lambda: bridge)
    with __import__("pytest").raises(asyncio.CancelledError):
        asyncio.run(pipeline.recv_result())


def test_revision_only_updates_tsf_composition(monkeypatch):
    bridge = FakeBridge(begin=False)
    typed = []
    monkeypatch.setattr(pipeline, "type_result", lambda text: typed.append(text))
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
    )
    assert bridge.cancels == ["task"]
    assert typed == [] and history == []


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


def test_final_commit_gates_history_stats_and_completion_sound(monkeypatch):
    now = time.time()
    bridge = FakeBridge()
    bridge.owned = "task"
    recorded: list[Any] = []
    monkeypatch.setattr(pipeline, "should_polish_text", lambda _text: False)
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: 3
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
        ),
        bridge,
    )
    assert bridge.commits == [("task", "final text")]
    assert recorded and played == [True]


def test_final_emits_user_visible_asr_polish_and_timing_timeline(monkeypatch):
    now = time.time()
    bridge = FakeBridge()
    bridge.owned = "task"
    records: list[tuple[str, str, str, dict[str, Any]]] = []

    async def fake_polish(_text, **_kwargs):
        return "润色后的文本"

    def capture_log(_logger, level, event, message, **fields):
        records.append((level, event, message, fields))
        return event

    monkeypatch.setattr(pipeline, "should_polish_text", lambda _text: True)
    monkeypatch.setattr(pipeline, "polish_text", fake_polish)
    monkeypatch.setattr(pipeline, "log_event", capture_log)
    monkeypatch.setattr(
        pipeline, "record_input_characters", lambda *_args, **_kwargs: 3
    )
    monkeypatch.setattr(
        pipeline, "record_finalized_text", lambda *_args, **_kwargs: None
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
    assert info_records[-1][2].startswith("总耗时：")


def test_unconfirmed_rollback_suppresses_final_paste_and_history(monkeypatch):
    now = time.time()
    bridge = FakeBridge(commit=False, cancel=False)
    bridge.owned = "task"
    typed = []
    recorded = []

    async def fake_type(text):
        typed.append(text)

    monkeypatch.setattr(pipeline, "type_result", fake_type)
    monkeypatch.setattr(pipeline, "should_polish_text", lambda _text: False)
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
