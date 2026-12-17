from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest

from src.keyboard import recording_controller, recording_media, shortcut_handler
from src.keyboard.recording_media import RecordingMedia
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode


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
    assert recording_media.is_feedback_audio_process("ffplay.exe")
    assert recording_media.is_feedback_audio_process("CapsWriter.WinUI.exe")
    assert recording_media.is_feedback_audio_process("CAPSWRITER.WINUI.EXE")
    assert not recording_media.is_feedback_audio_process("music.exe")
    assert not recording_media.is_feedback_audio_process(None)


def test_recording_mute_preserves_feedback_audio_sessions(monkeypatch) -> None:
    media = RecordingMedia()
    native = FakeSession("CapsWriter.WinUI.exe")
    legacy = FakeSession("ffplay.exe")
    other = FakeSession("music.exe")
    monkeypatch.setattr(
        recording_media.AudioUtilities,
        "GetAllSessions",
        lambda: [native, legacy, other],
    )

    media.mute()
    media.unmute()

    assert native.SimpleAudioVolume.mute_values == []
    assert legacy.SimpleAudioVolume.mute_values == []
    assert other.SimpleAudioVolume.mute_values == [1, 0]


@pytest.mark.parametrize("stop", ["finish_task", "cancel_task"])
def test_restore_only_recording_changes_once_even_after_config_change(
    channels, monkeypatch, stop
) -> None:
    media = RecordingMedia()
    muted = FakeSession("browser.exe")
    muted.SimpleAudioVolume.muted = True
    audible = FakeSession("music.exe")
    monkeypatch.setattr(
        recording_media.AudioUtilities, "GetAllSessions", lambda: [muted, audible]
    )
    media.mute()
    media.mute()
    monkeypatch.setattr(shortcut_handler.Config, "mute_other_audio", False)
    _stop_capture(channels, monkeypatch, media, stop)
    assert audible.SimpleAudioVolume.mute_values == [1, 0]
    audible.SimpleAudioVolume.muted = True
    media.unmute()
    assert audible.SimpleAudioVolume.muted
    assert muted.SimpleAudioVolume.mute_values == []


def test_unreadable_process_name_does_not_disable_volume_control(monkeypatch) -> None:
    session = FakeSession("unknown.exe")

    def denied():
        raise PermissionError("process name unavailable")

    monkeypatch.setattr(session.Process, "name", denied)
    monkeypatch.setattr(
        recording_media.AudioUtilities, "GetAllSessions", lambda: [session]
    )
    media = RecordingMedia()
    media.mute()
    media.unmute()
    assert session.SimpleAudioVolume.mute_values == [1, 0]


def test_failed_audio_sessions_do_not_affect_other_sessions(monkeypatch) -> None:
    media = RecordingMedia()
    unreadable, unwritable, expired, healthy = [
        FakeSession(f"app{i}.exe") for i in range(4)
    ]

    def fail(*_):
        raise OSError("Audio session disconnected")

    monkeypatch.setattr(unreadable.SimpleAudioVolume, "GetMute", fail)
    monkeypatch.setattr(unwritable.SimpleAudioVolume, "SetMute", fail)
    monkeypatch.setattr(
        recording_media.AudioUtilities,
        "GetAllSessions",
        lambda: [unreadable, unwritable, expired, healthy],
    )
    media.mute()
    monkeypatch.setattr(recording_media.AudioUtilities, "GetAllSessions", fail)
    media.mute()
    monkeypatch.delattr(unwritable.SimpleAudioVolume, "SetMute")
    monkeypatch.setattr(expired.SimpleAudioVolume, "SetMute", fail)
    media.unmute()
    monkeypatch.delattr(expired.SimpleAudioVolume, "SetMute")
    media.unmute()
    assert unreadable.SimpleAudioVolume.mute_values == []
    assert unwritable.SimpleAudioVolume.mute_values == []
    assert expired.SimpleAudioVolume.mute_values == [1]
    assert healthy.SimpleAudioVolume.mute_values == [1, 0]


@pytest.mark.parametrize("stop", ["finish_task", "cancel_task"])
def test_paused_audio_resumes_even_if_user_disables_pause_mid_recording(
    channels, monkeypatch, stop
):
    media = RecordingMedia()
    keys = []
    monkeypatch.setattr(
        recording_media, "audio_playering_app_name", lambda _: "music.exe"
    )
    monkeypatch.setattr(recording_media.keyboard, "send", keys.append)
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", True)
    media.pause()
    assert media.paused
    monkeypatch.setattr(shortcut_handler.Config, "pause_other_audio", False)
    _stop_capture(channels, monkeypatch, media, stop)
    media.resume()
    assert keys == ["play/pause", "play/pause"]
    assert not media.paused


def _stop_capture(channels, monkeypatch, media, stop):
    controller = shortcut_handler.controller
    monkeypatch.setattr(controller, "media", media)
    monkeypatch.setattr(controller.status, "stop", lambda: None)
    monkeypatch.setattr(recording_controller, "emit_status_overlay", lambda *_: None)
    monkeypatch.setattr(recording_controller, "stream_stop", lambda: None)
    monkeypatch.setattr(shortcut_handler.Config, "play_stop_music", False)

    async def run():
        channels.loop = asyncio.get_running_loop()
        channels.capture.begin(
            DictationTask("current", RecordingMode.POLISH), 1.0, loop=channels.loop
        )
        getattr(shortcut_handler, stop)()
        assert controller.media is None

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["scan", "key"])
def test_pause_failure_does_not_send_unowned_resume(monkeypatch, failure):
    def fail(*_):
        raise OSError("no media session")

    media = RecordingMedia()
    monkeypatch.setattr(
        recording_media,
        "audio_playering_app_name",
        fail if failure == "scan" else lambda _: "music.exe",
    )
    monkeypatch.setattr(recording_media.keyboard, "send", fail)
    media.pause()
    assert not media.paused
    monkeypatch.setattr(recording_media.keyboard, "send", pytest.fail)
    media.resume()
