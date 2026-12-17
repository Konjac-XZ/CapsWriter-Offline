import asyncio
import time

import pytest

from src.infra.cosmic import Cosmic
from src.pipeline import recv_result as pipeline
from src.provider.domain import TranscriptionTiming
from src.transcribe.events import RecordingMode, TranscriptionFinalEvent
from src.tsf_ipc.bridge import TsfSpeechTipBridge
from src.tsf_ipc.protocol import Operation
from tests.test_tsf_ipc_bridge import FakeBroker
from tests.test_tsf_pipeline_integration import FakeBridge, _run_one


def _abandon():
    Cosmic.abandon_requested = True
    Cosmic.abandoned_task_ids.add("task")


@pytest.fixture(autouse=True)
def isolate_delivery(monkeypatch):
    monkeypatch.setattr(Cosmic, "abandoned_task_ids", set())
    monkeypatch.setattr(Cosmic, "abandon_requested", False)
    monkeypatch.setattr(Cosmic, "active_task_id", "task")
    monkeypatch.setattr(pipeline, "type_result", pytest.fail)
    monkeypatch.setattr(pipeline.clipman, "init", pytest.fail)
    monkeypatch.setattr(pipeline, "record_input_characters", pytest.fail)


@pytest.mark.parametrize("polish", [True, False])
def test_escape_during_initial_preview_prevents_new_request(monkeypatch, polish):
    class AbandonOnPreview(FakeBridge):
        async def begin_or_revise(self, task_id, text, style):
            _abandon()
            return await super().begin_or_revise(task_id, text, style)

    monkeypatch.setattr(pipeline, "should_polish_text", lambda text: polish)
    monkeypatch.setattr(pipeline, "polish_text", pytest.fail)
    monkeypatch.setattr(pipeline, "translate_text", pytest.fail)
    now = time.time()
    bridge = AbandonOnPreview()
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task",
            text="source",
            timing=TranscriptionTiming(now - 1, now, now),
            recording_mode=RecordingMode.TRANSLATE,
        ),
        bridge,
    )
    assert bridge.cancels == ["task"]
    assert not bridge.commits
    assert not Cosmic.last_request_final_text
    assert not Cosmic.abandon_requested
    assert not Cosmic.abandoned_task_ids
    assert Cosmic.active_task_id is None


@pytest.mark.parametrize("rollback", [True, False])
def test_escape_during_rollback_never_pastes_or_copies(monkeypatch, rollback):
    class AbandonOnRollback(FakeBridge):
        async def cancel(self, task_id):
            _abandon()
            return await super().cancel(task_id)

    bridge = AbandonOnRollback(commit=False, cancel=rollback)
    bridge.owned = "task"
    monkeypatch.setattr(pipeline, "should_polish_text", lambda text: False)
    now = time.time()
    _run_one(
        monkeypatch,
        TranscriptionFinalEvent(
            task_id="task", text="source", timing=TranscriptionTiming(now - 1, now, now)
        ),
        bridge,
    )
    assert bridge.cancels == ["task"]
    assert not Cosmic.last_request_final_text
    assert not Cosmic.abandoned_task_ids


def test_escape_during_final_revise_rolls_back_before_commit(monkeypatch):
    class AbandonOnRevise(FakeBroker):
        async def request(self, frame, timeout, **kwargs):
            if frame.operation == Operation.REVISE and frame.text == "final":
                _abandon()
            return await super().request(frame, timeout, **kwargs)

    monkeypatch.setattr("src.tsf_ipc.bridge.platform.system", lambda: "Windows")
    monkeypatch.setattr(pipeline.Config, "tsf_speech_tip_enabled", True)
    broker = AbandonOnRevise()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task", "draft")
        result = await pipeline._deliver_final(bridge, "task", "final")
        assert result == pipeline.DeliveryOutcome.CANCELLED

    asyncio.run(exercise())
    operations = [frame.operation for frame in broker.frames]
    assert Operation.COMMIT not in operations
    assert operations[-1] == Operation.CANCEL
