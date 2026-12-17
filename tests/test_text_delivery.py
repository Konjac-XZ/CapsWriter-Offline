"""No real keyboard, clipboard or text target is touched."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.pipeline import type_result
from src.pipeline.delivery import TextDeliveryService
from src.pipeline.dictation import DeliveryOutcome, DictationTask, Phase
from src.transcribe.events import RecordingMode


@pytest.mark.parametrize(
    ("stage", "restore", "expected", "contents"),
    [
        ("cancel_read", False, DeliveryOutcome.CANCELLED, "original"),
        ("cancel_write", False, DeliveryOutcome.CANCELLED, "original"),
        ("cancel_write", True, DeliveryOutcome.CANCELLED, "original"),
        ("restore_error", True, DeliveryOutcome.FALLBACK_PASTED, "final"),
        ("readback_error", True, DeliveryOutcome.FALLBACK_PASTED, "final"),
        ("copy_again", True, DeliveryOutcome.FALLBACK_PASTED, "new"),
        ("copy_same", True, DeliveryOutcome.FALLBACK_PASTED, "final"),
        ("normal", True, DeliveryOutcome.FALLBACK_PASTED, "original"),
        ("normal", False, DeliveryOutcome.FALLBACK_PASTED, "final"),
    ],
)
def test_paste_boundaries(monkeypatch, stage, restore, expected, contents):
    job = DictationTask("task", RecordingMode.POLISH)
    clipboard = ["original"]
    writes, sent = [], []

    def read():
        if stage == "cancel_read":
            job.request_cancel()
        if stage == "readback_error" and sent:
            raise OSError("clipboard unavailable")
        return clipboard[0]

    def write(value):
        writes.append(value)
        if stage == "restore_error" and value == "original":
            raise OSError("restore unavailable")
        clipboard[0] = value
        if stage == "cancel_write":
            job.request_cancel()

    async def wait(_delay):
        if stage == "copy_again":
            clipboard[0] = "new"

    monkeypatch.setattr(
        type_result,
        "_clipboard_sequence",
        lambda: 2 if stage == "copy_same" and sent else 1,
    )
    monkeypatch.setattr(
        type_result,
        "Config",
        SimpleNamespace(paste=True, restore_clipboard_after_paste=restore),
    )
    monkeypatch.setattr(
        type_result, "clipman", SimpleNamespace(init=lambda: None, get=read, set=write)
    )
    monkeypatch.setattr(
        type_result,
        "keyboard",
        SimpleNamespace(send=lambda _: sent.append(clipboard[0])),
    )
    monkeypatch.setattr(type_result, "asyncio", SimpleNamespace(sleep=wait))
    monkeypatch.setattr(
        type_result, "platform", SimpleNamespace(system=lambda: "Windows")
    )
    target = Mock()
    target.owns_task.return_value = False
    target.take_failed_termination_rollback.return_value = False
    target.can_fallback_to_foreground.return_value = True
    delivery = TextDeliveryService(target, type_result.type_result, Mock(), Mock())
    job.start_recognition()
    result = asyncio.run(delivery.deliver(job, "final"))
    assert result is expected
    assert sent == ([] if expected is DeliveryOutcome.CANCELLED else ["final"])
    assert clipboard == [contents]
    if stage == "cancel_read":
        assert writes == []


@pytest.mark.parametrize(
    ("commit", "rollback", "allowed", "outcome"),
    [
        (True, False, False, DeliveryOutcome.COMMITTED),
        (False, True, True, DeliveryOutcome.FALLBACK_PASTED),
        (False, False, True, DeliveryOutcome.SUPPRESSED),
        (False, True, False, DeliveryOutcome.TARGET_CHANGED),
    ],
)
def test_direct_delivery_and_recovery_are_exclusive(commit, rollback, allowed, outcome):
    target = Mock()
    target.owns_task.return_value = True
    target.commit = AsyncMock(return_value=commit)
    target.cancel = AsyncMock(return_value=rollback)
    target.can_fallback_to_foreground.return_value = allowed
    paste = AsyncMock(return_value=True)
    clipboard, report = Mock(), Mock()
    delivery = TextDeliveryService(target, paste, clipboard, report)
    job = DictationTask("task", RecordingMode.POLISH)
    job.start_recognition()
    assert asyncio.run(delivery.deliver(job, "final")) is outcome
    target.commit.assert_awaited_once()
    assert target.cancel.await_count == int(not commit)
    assert paste.await_count == int(outcome is DeliveryOutcome.FALLBACK_PASTED)
    if outcome in (DeliveryOutcome.SUPPRESSED, DeliveryOutcome.TARGET_CHANGED):
        assert job.phase is Phase.UNCONFIRMED
        clipboard.set.assert_called_once_with("final")
        report.assert_called_once()
    else:
        assert job.phase is Phase.DELIVERED
        clipboard.set.assert_not_called()
        report.assert_not_called()
    assert job.final_text == "final"


@pytest.mark.parametrize("cancelled", [True, False])
def test_lost_commit_reply_never_dispatches_a_second_input(cancelled):
    job = DictationTask("task", RecordingMode.POLISH)
    job.start_recognition()

    async def lost(*args, **kwargs):
        if cancelled:
            job.request_cancel()
        raise OSError("reply lost after input request")

    target = Mock()
    target.owns_task.return_value = True
    target.commit = AsyncMock(side_effect=lost)
    target.cancel = AsyncMock(return_value=True)
    paste, clipboard, report = AsyncMock(), Mock(), Mock()
    delivery = TextDeliveryService(target, paste, clipboard, report)
    outcome = asyncio.run(delivery.deliver(job, "final"))
    assert outcome is (
        DeliveryOutcome.CANCELLED if cancelled else DeliveryOutcome.SUPPRESSED
    )
    target.cancel.assert_awaited_once_with("task")
    paste.assert_not_awaited()
    assert clipboard.set.call_count == report.call_count == int(not cancelled)
