import asyncio
from concurrent.futures import Future

from src.keyboard import shortcut_handler
from src.keyboard.recording_controller import RecordingController
from src.pipeline.channels import DictationChannels
from src.pipeline.recv_result import recv_result
from src.provider.domain import TranscriptionTiming
from src.transcribe.events import RecordingMode, TranscriptionEmptyEvent


def test_recording_cancellation_belongs_to_one_controller():
    left, right = DictationChannels(), DictationChannels()
    first = left.dictation.claim(RecordingMode.POLISH)
    second = right.dictation.claim(RecordingMode.TRANSLATE)
    assert first and second
    controller = RecordingController(lambda callback: Future(), channels=left)
    controller.signal_abandon()
    assert first.cancelled
    assert not second.cancelled
    assert left.capture is not right.capture


def test_result_consumer_uses_its_own_session_and_queue(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from src.pipeline import recv_result as results

    monkeypatch.setattr(results, "get_tsf_speech_tip_bridge", Mock())
    monkeypatch.setattr(results, "_handle_empty", AsyncMock())
    monkeypatch.setattr(results, "_emit_status_overlay", Mock())

    async def run():
        a, b = DictationChannels(), DictationChannels()
        for channels in (a, b):
            job = channels.dictation.claim(RecordingMode.POLISH, task_id="same")
            assert job
            channels.dictation.finish_sender(job)
        consumer = asyncio.create_task(recv_result(a.dictation, a.queue_out))
        try:
            a.queue_out.put_nowait(
                TranscriptionEmptyEvent(
                    task_id="same", timing=TranscriptionTiming(1, 2, 3)
                )
            )
            await asyncio.wait_for(a.queue_out.join(), 2)
            assert not a.dictation.busy
            assert b.dictation.busy
            assert b.queue_out.empty()
        finally:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)

    asyncio.run(run())


def test_partial_keyboard_registration_is_reversible(monkeypatch):
    import pytest

    removed = []
    monkeypatch.setattr(
        shortcut_handler, "_ensure_record_shortcut_worker", lambda: None
    )
    monkeypatch.setattr(
        shortcut_handler, "native_record_shortcut_matches", lambda *a: False
    )
    monkeypatch.setattr(shortcut_handler, "_unbind", [])

    def register(key, callback, **kwargs):
        if key == "esc":
            raise RuntimeError("hook failed")
        return lambda: removed.append(key)

    monkeypatch.setattr(shortcut_handler.keyboard, "hook_key", register)
    with pytest.raises(RuntimeError, match="hook failed"):
        shortcut_handler.bond_shortcut()
    shortcut_handler.unbind_shortcuts()
    assert removed
    count = len(removed)
    shortcut_handler.unbind_shortcuts()
    assert len(removed) == count


def test_recording_worker_closes_after_accepted_actions(monkeypatch):
    import queue

    events = []
    monkeypatch.setattr(shortcut_handler, "_record_shortcut_worker", None)
    monkeypatch.setattr(
        shortcut_handler, "_record_shortcut_events", queue.SimpleQueue()
    )
    monkeypatch.setattr(shortcut_handler, "_worker_closing", False)
    monkeypatch.setattr(
        shortcut_handler.comtypes, "CoInitializeEx", lambda *_: events.append("started")
    )
    monkeypatch.setattr(
        shortcut_handler.comtypes, "CoUninitialize", lambda: events.append("released")
    )

    async def run():
        pending = shortcut_handler.queue_recording_action(
            lambda: events.append("restored")
        )
        await asyncio.wait_for(shortcut_handler.shutdown_recording_worker(), 2)
        await asyncio.wrap_future(pending)
        await shortcut_handler.shutdown_recording_worker()
        late = shortcut_handler.queue_recording_action(lambda: events.append("late"))
        assert late.cancelled()
        assert events == ["started", "restored", "released"]

    asyncio.run(run())
