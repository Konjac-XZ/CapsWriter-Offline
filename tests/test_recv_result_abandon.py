import asyncio
from unittest.mock import Mock

import pytest

from src.pipeline import recv_result as pipeline
from src.pipeline.dictation import Phase
from src.transcribe.events import RecordingMode
from src.tsf_ipc.bridge import SpeechTipBroker, TsfSpeechTipBridge
from src.tsf_ipc.protocol import Frame, Operation, Status
from src.tsf_ipc.windows_pipe import BrokerReply
from tests.support.dictation import DictationHarness


@pytest.mark.parametrize("polish", [True, False])
def test_escape_during_initial_preview_prevents_new_request(
    channels, monkeypatch, polish
):
    async def run():
        async with DictationHarness(monkeypatch, channels, polish=polish) as h:
            h.delivery.preview.pause()
            job = h.start(RecordingMode.TRANSLATE)
            await h.delivery.preview.wait()
            job.request_cancel()
            h.delivery.preview.resume()
            await h.finish()
            assert job.phase is Phase.CANCELLED
            assert h.delivery.cancels == [job.task_id]
            assert not h.phases and not h.delivery.commits and not h.stats
            assert not h.session.latest.text
            assert h.session.current is None

    asyncio.run(run())


@pytest.mark.parametrize("rollback", [True, False])
def test_escape_during_rollback_never_pastes_or_copies(channels, monkeypatch, rollback):
    async def run():
        async with DictationHarness(monkeypatch, channels, polish=False) as h:
            h.delivery.commit_ok = False
            h.delivery.rollback_ok = rollback
            h.delivery.rollback.pause()
            job = h.start(RecordingMode.POLISH)
            h.delivery.owner = job.task_id
            await h.delivery.rollback.wait()
            job.request_cancel()
            h.delivery.rollback.resume()
            await h.finish()
            assert job.phase is Phase.CANCELLED
            assert h.delivery.cancels == [job.task_id]
            assert not h.stats and not h.session.latest.text
            assert h.session.current is None

    asyncio.run(run())


def test_escape_during_final_revise_rolls_back_before_commit(monkeypatch):
    monkeypatch.setattr("src.tsf_ipc.bridge.platform.system", lambda: "Windows")
    monkeypatch.setattr(pipeline.Config, "tsf_speech_tip_enabled", True)
    monkeypatch.setattr(pipeline, "type_result", pytest.fail)
    monkeypatch.setattr(pipeline.clipman, "init", pytest.fail)
    monkeypatch.setattr(pipeline, "record_input_characters", pytest.fail)
    job = pipeline.DictationTask("task", RecordingMode.POLISH)
    operations = []

    async def acknowledge(frame, timeout, **kwargs):
        operations.append(frame.operation)
        if frame.operation == Operation.REVISE and frame.text == "final":
            job.request_cancel()
        return BrokerReply(
            Frame(
                frame.operation | Operation.ACK_FLAG,
                frame.session_id,
                frame.revision,
                status=Status.APPLIED,
            ),
            process_id=1234,
            process_name="Editor.exe",
        )

    broker = Mock(spec=SpeechTipBroker)
    broker.request.side_effect = acknowledge
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task", "draft")
        result = await pipeline._deliver_final(bridge, job, "final")
        assert result == pipeline.DeliveryOutcome.CANCELLED

    asyncio.run(exercise())
    assert Operation.COMMIT not in operations
    assert operations[-1] == Operation.CANCEL
