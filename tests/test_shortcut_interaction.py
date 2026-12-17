"""Interaction characterization independent of microphone and native key hooks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.keyboard import shortcut_handler as hooks
from src.transcribe.events import RecordingMode


@pytest.fixture
def recording_keys(channels, monkeypatch):
    monkeypatch.setattr(hooks.Config, "speech_recognition_shortcut", "f15")
    monkeypatch.setattr(hooks, "keys", hooks.ShortcutInteraction())
    capture = SimpleNamespace(active=False)
    monkeypatch.setattr(channels, "capture", capture)
    calls = []

    def start(mode):
        calls.append(mode)
        capture.active = True

    def finish():
        calls.append("finish")
        capture.active = False

    monkeypatch.setattr(hooks, "launch_task", start)
    monkeypatch.setattr(hooks, "finish_task", finish)
    return calls


@pytest.mark.parametrize(
    ("events", "calls"),
    [
        ("P P P", ["polish"]),
        ("T T T", ["translate"]),
        ("P p P", ["polish", "finish"]),
        ("T t T", ["translate", "finish"]),
        ("P T", ["polish", "finish"]),
        ("T P", ["translate", "finish"]),
        ("P T P T p P", ["polish", "finish", "polish"]),
        ("T P p T t T", ["translate", "finish", "translate"]),
        ("p t", []),
    ],
)
def test_recording_edges_keep_modes_independent(recording_keys, events, calls):
    """Upper case is key down, lower case key up."""
    for token in events.split():
        mode, name = (
            (RecordingMode.TRANSLATE, "f16")
            if token.lower() == "t"
            else (RecordingMode.POLISH, "f15")
        )
        event = hooks.keyboard.KeyboardEvent(
            "down" if token.isupper() else "up", 1, name
        )
        hooks.record_shortcut_handler(event, mode)
    assert recording_keys == calls


def test_wrong_side_modifier_and_unknown_events_do_not_latch(
    recording_keys, monkeypatch
):
    monkeypatch.setattr(hooks.Config, "speech_recognition_shortcut", "right ctrl")
    for kind, name in (("down", "left ctrl"), ("unknown", "right ctrl")):
        hooks.record_shortcut_handler(hooks.keyboard.KeyboardEvent(kind, 29, name))
    assert not recording_keys
    hooks.record_shortcut_handler(
        hooks.keyboard.KeyboardEvent("down", 29, "right ctrl")
    )
    assert recording_keys == [RecordingMode.POLISH]


def test_escape_latches_consumed_press_until_release_across_replacement(
    channels, recording_keys, monkeypatch
):
    abandon = Mock()
    monkeypatch.setattr(hooks, "request_abandon_current_task", abandon)
    monkeypatch.setattr(hooks, "gui_event", lambda *_args, **_kwargs: None)
    down = hooks.keyboard.KeyboardEvent("down", 1, "esc")
    up = hooks.keyboard.KeyboardEvent("up", 1, "esc")
    first = channels.dictation.claim(RecordingMode.POLISH)
    assert first
    assert not hooks.escape_abort_handler(down)
    channels.dictation.abort_start(first)
    assert channels.dictation.claim(RecordingMode.TRANSLATE)
    assert not hooks.escape_abort_handler(down)
    assert not hooks.escape_abort_handler(up)
    abandon.assert_called_once()
    assert not hooks.escape_abort_handler(down)
    assert abandon.call_count == 2


@pytest.mark.parametrize(
    ("mode", "name"), [(RecordingMode.POLISH, "f15"), (RecordingMode.TRANSLATE, "f16")]
)
def test_abandon_does_not_release_a_physically_held_key(
    channels, recording_keys, monkeypatch, mode, name
):
    down = hooks.keyboard.KeyboardEvent("down", 1, name)
    up = hooks.keyboard.KeyboardEvent("up", 1, name)
    job = channels.dictation.claim(mode)
    assert job is not None
    monkeypatch.setattr(hooks.controller, "signal_abandon", lambda: job.task_id)
    monkeypatch.setattr(hooks, "queue_recording_action", lambda callback: callback())

    def stop(_owner):
        hooks.finish_task()
        channels.dictation.abort_start(job)

    monkeypatch.setattr(hooks.controller, "restore_abandoned", stop)
    hooks.record_shortcut_handler(down, mode)
    hooks.request_abandon_current_task()
    hooks.record_shortcut_handler(down, mode)
    assert recording_keys == [mode, "finish"]
    hooks.record_shortcut_handler(up, mode)
    hooks.record_shortcut_handler(down, mode)
    assert recording_keys == [mode, "finish", mode]
