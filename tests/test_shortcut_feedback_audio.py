from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from src.keyboard import shortcut_handler


@dataclass
class FakeVolume:
    mute_values: list[int] = field(default_factory=list)
    muted: bool = False

    def GetMute(self) -> bool:
        return self.muted

    def SetMute(self, value: int, _event_context) -> None:
        self.mute_values.append(value)
        self.muted = bool(value)


class FakeProcess:
    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name


class FakeSession:
    def __init__(self, process_name: str) -> None:
        self.Process = FakeProcess(process_name)
        self.SimpleAudioVolume = FakeVolume()


def test_feedback_process_matching_is_case_insensitive() -> None:
    assert shortcut_handler._is_feedback_audio_process("ffplay.exe")
    assert shortcut_handler._is_feedback_audio_process("CapsWriter.WinUI.exe")
    assert shortcut_handler._is_feedback_audio_process("CAPSWRITER.WINUI.EXE")
    assert not shortcut_handler._is_feedback_audio_process("music.exe")
    assert not shortcut_handler._is_feedback_audio_process(None)


def test_recording_mute_preserves_feedback_audio_sessions(monkeypatch) -> None:
    native = FakeSession("CapsWriter.WinUI.exe")
    legacy = FakeSession("ffplay.exe")
    other = FakeSession("music.exe")
    monkeypatch.setattr(
        shortcut_handler.AudioUtilities,
        "GetAllSessions",
        lambda: [native, legacy, other],
    )

    shortcut_handler.mute_all_sessions()
    shortcut_handler.unmute_all_sessions()

    assert native.SimpleAudioVolume.mute_values == []
    assert legacy.SimpleAudioVolume.mute_values == []
    assert other.SimpleAudioVolume.mute_values == [1, 0]


@pytest.mark.parametrize("stop", ["finish_task", "cancel_task"])
def test_restore_only_recording_changes_once_even_after_config_change(
    monkeypatch, stop
) -> None:
    from src.audio import recording

    muted = FakeSession("browser.exe")
    muted.SimpleAudioVolume.muted = True
    audible = FakeSession("music.exe")
    monkeypatch.setattr(
        shortcut_handler.AudioUtilities, "GetAllSessions", lambda: [muted, audible]
    )
    monkeypatch.setattr(recording, "end_recording", lambda *_: None)
    monkeypatch.setattr(shortcut_handler.status, "stop", lambda: None)
    monkeypatch.setattr(shortcut_handler, "_emit_status_overlay", lambda *_: None)
    monkeypatch.setattr(shortcut_handler.Cosmic, "loop", None)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", False)
    monkeypatch.setattr(shortcut_handler, "stream_stop", lambda: None)
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", True)
    shortcut_handler.mute_all_sessions()
    shortcut_handler.mute_all_sessions()
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", False)
    getattr(shortcut_handler, stop)()
    assert audible.SimpleAudioVolume.mute_values == [1, 0]
    audible.SimpleAudioVolume.muted = True
    shortcut_handler.unmute_all_sessions()
    assert audible.SimpleAudioVolume.muted
    assert muted.SimpleAudioVolume.mute_values == []


def test_failed_audio_sessions_do_not_affect_other_sessions(monkeypatch) -> None:
    unreadable, unwritable, expired, healthy = [
        FakeSession(f"app{i}.exe") for i in range(4)
    ]

    def fail(*_):
        raise OSError("Audio session disconnected")

    monkeypatch.setattr(unreadable.SimpleAudioVolume, "GetMute", fail)
    monkeypatch.setattr(unwritable.SimpleAudioVolume, "SetMute", fail)
    monkeypatch.setattr(
        shortcut_handler.AudioUtilities,
        "GetAllSessions",
        lambda: [unreadable, unwritable, expired, healthy],
    )
    shortcut_handler.mute_all_sessions()
    monkeypatch.setattr(shortcut_handler.AudioUtilities, "GetAllSessions", fail)
    shortcut_handler.mute_all_sessions()
    monkeypatch.delattr(unwritable.SimpleAudioVolume, "SetMute")
    monkeypatch.setattr(expired.SimpleAudioVolume, "SetMute", fail)
    shortcut_handler.unmute_all_sessions()
    monkeypatch.delattr(expired.SimpleAudioVolume, "SetMute")
    shortcut_handler.unmute_all_sessions()
    assert unreadable.SimpleAudioVolume.mute_values == []
    assert unwritable.SimpleAudioVolume.mute_values == []
    assert expired.SimpleAudioVolume.mute_values == [1]
    assert healthy.SimpleAudioVolume.mute_values == [1, 0]
