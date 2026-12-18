import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.keyboard import play_music


def test_play_completion_sound_uses_native_async_wav(monkeypatch, tmp_path):
    sound_file = tmp_path / "bubble.wav"
    sound_file.write_bytes(b"test")
    calls = []
    fake_winsound = SimpleNamespace(
        SND_FILENAME=1,
        SND_ASYNC=2,
        SND_NODEFAULT=4,
        PlaySound=lambda path, flags: calls.append((path, flags)),
    )

    monkeypatch.setattr(play_music, "_resolve_audio_file", lambda path: sound_file)
    monkeypatch.setattr(play_music.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winsound", fake_winsound)

    play_music.play_completion_sound()

    assert calls == [(str(sound_file), 1 | 2 | 4)]


def test_native_gui_feedback_emits_cue_without_starting_player(monkeypatch):
    events = []
    monkeypatch.setenv("CAPSWRITER_GUI_PROTOCOL", "2")
    monkeypatch.setattr(
        "src.infra.gui_output.gui_event",
        lambda event, **payload: events.append((event, payload)),
    )
    monkeypatch.setattr(
        play_music,
        "play_music",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("ffplay path used")
        ),
    )

    play_music.play_feedback_sound("start", Path("assets/SpeechOn.mp3"), "31")
    play_music.play_feedback_sound("stop", Path("assets/SpeechOff.mp3"), "73")
    play_music.play_feedback_sound(
        "cancel", Path("assets/SpeechDisambiguation.wav"), "100"
    )
    play_music.play_completion_sound()
    play_music.play_completion_sound()

    expected = ["start", "stop", "cancel", "success", "success"]
    assert [(kind, data["cue"]) for kind, data in events] == [
        ("audio_cue", cue) for cue in expected
    ]
    assert len({data["feedback_id"] for _, data in events}) == len(expected)
    assert all(data["feedback_id"] and data["emitted_at"] > 0 for _, data in events)
    assert [data["volume"] for _, data in events] == [31, 73, 100, 100, 100]


@pytest.mark.parametrize("cue, name", [("start", "SpeechOn.mp3"), ("stop", "tone.wav")])
def test_native_feedback_honors_custom_files(monkeypatch, tmp_path, cue, name):
    calls = []
    path = tmp_path / name
    monkeypatch.setenv("CAPSWRITER_GUI_PROTOCOL", "2")
    monkeypatch.setattr(
        "src.infra.gui_output.gui_event", lambda *_a, **_kw: pytest.fail()
    )
    monkeypatch.setattr(play_music, "play_music", lambda *args: calls.append(args))

    play_music.play_feedback_sound(cue, path, "46")

    assert calls == [(path, "46")]


@pytest.mark.parametrize("path", ["assets/SpeechOn.wav", "custom.wav"])
def test_native_feedback_zero_volume_is_silent(monkeypatch, path):
    monkeypatch.setenv("CAPSWRITER_GUI_PROTOCOL", "2")
    monkeypatch.setattr(
        "src.infra.gui_output.gui_event", lambda *_a, **_kw: pytest.fail()
    )
    monkeypatch.setattr(play_music, "play_music", lambda *_a, **_kw: pytest.fail())
    play_music.play_feedback_sound("start", Path(path), "0")


def test_standalone_backend_feedback_keeps_existing_player(monkeypatch, tmp_path):
    calls = []
    sound_file = tmp_path / "SpeechOff.mp3"
    monkeypatch.delenv("CAPSWRITER_GUI_PROTOCOL", raising=False)
    monkeypatch.setattr(
        play_music,
        "play_music",
        lambda path, volume: calls.append((path, volume)),
    )

    play_music.play_feedback_sound("stop", sound_file, "75")

    assert calls == [(sound_file, "75")]
