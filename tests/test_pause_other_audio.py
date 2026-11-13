from types import SimpleNamespace
from unittest.mock import Mock

from pycaw.pycaw import AudioUtilities

from src.keyboard.pause_other_audio import audio_playering_app_name


def _session(name: str, peak: float = 0.5, state: int = 1):
    meter = Mock()
    meter.GetPeakValue.return_value = peak
    control = Mock()
    control.QueryInterface.return_value = meter
    return SimpleNamespace(
        State=state,
        Process=SimpleNamespace(name=lambda: name),
        _ctl=control,
    )


def test_keepalive_and_cue_sessions_do_not_probe_meters_or_mask_music(monkeypatch):
    keepalive = _session("CapsWriter.WinUI.exe")
    feedback = _session("FFPLAY.EXE")
    inactive = _session("inactive.exe", state=0)
    silent = _session("silent.exe", peak=0)
    music = _session("music.exe")
    monkeypatch.setattr(
        AudioUtilities,
        "GetAllSessions",
        lambda: [keepalive, feedback, inactive, silent, music],
    )

    assert (
        audio_playering_app_name({"capswriter.winui.exe", "ffplay.exe"}) == "music.exe"
    )
    keepalive._ctl.QueryInterface.assert_not_called()
    feedback._ctl.QueryInterface.assert_not_called()
    inactive._ctl.QueryInterface.assert_not_called()


def test_expired_session_does_not_prevent_detecting_music(monkeypatch):
    expired = _session("expired.exe")
    expired._ctl.QueryInterface.side_effect = OSError("session disconnected")
    monkeypatch.setattr(
        AudioUtilities, "GetAllSessions", lambda: [expired, _session("music.exe")]
    )

    assert audio_playering_app_name() == "music.exe"
