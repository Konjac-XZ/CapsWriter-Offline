from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

from src.infra.cosmic import Cosmic
from src.keyboard import shortcut_handler


class _RunningTask:
    def done(self) -> bool:
        return False


def test_launch_does_not_overlap_unfinished_audio_consumer(monkeypatch) -> None:
    previous_on = Cosmic.on
    previous_active_task_id = Cosmic.active_task_id
    previous_transcribe_busy = Cosmic.transcribe_busy
    previous_active_send_task = Cosmic.active_send_task
    overlay = Mock()
    launch_sound = Mock()

    Cosmic.on = False
    Cosmic.active_task_id = "previous-task"
    Cosmic.transcribe_busy = True
    Cosmic.active_send_task = cast(Any, _RunningTask())
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", overlay)
    monkeypatch.setattr(
        shortcut_handler, "play_feedback_sound", launch_sound, raising=False
    )

    try:
        shortcut_handler.launch_task()
    finally:
        Cosmic.on = previous_on
        Cosmic.active_task_id = previous_active_task_id
        Cosmic.transcribe_busy = previous_transcribe_busy
        Cosmic.active_send_task = previous_active_send_task

    overlay.assert_called_once_with("show", "transcribing")
    launch_sound.assert_not_called()
