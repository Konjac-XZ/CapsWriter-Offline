"""Remember only the playback changes made by one recording's COM worker."""

from __future__ import annotations

import logging
from typing import Any

from pycaw.pycaw import AudioUtilities

import keyboard
from src.keyboard.hotkey_timing import debug_log, timed_step
from src.keyboard.pause_other_audio import audio_playering_app_name

_LOGGER = logging.getLogger("capswriter.keyboard.recording_media")
FEEDBACK_AUDIO_PROCESSES = frozenset({"ffplay.exe", "capswriter.winui.exe"})


def is_feedback_audio_process(name: str | None) -> bool:
    return name is not None and name.casefold() in FEEDBACK_AUDIO_PROCESSES


class RecordingMedia:
    """All Core Audio handles stay on the worker that obtained them."""

    def __init__(self) -> None:
        self._muted: list[Any] = []
        self.paused = False

    def mute(self) -> None:
        try:
            with timed_step("mute:GetAllSessions"):
                sessions = AudioUtilities.GetAllSessions()
        except Exception:
            _LOGGER.warning("无法枚举音频会话，继续录音", exc_info=True)
            return
        muted_count = feedback_skipped = 0
        for session in sessions:
            try:
                process = session.Process
                name = process.name() if process else None
            except Exception:
                # Windows may deny process metadata while volume controls still work.
                name = None
            if is_feedback_audio_process(name):
                feedback_skipped += 1
                continue
            try:
                volume = session.SimpleAudioVolume
                if not volume.GetMute():
                    volume.SetMute(1, None)
                    self._muted.append(volume)
                    muted_count += 1
            except Exception:
                # A process or its audio session can disappear while enumerating.
                continue
        debug_log(
            f"mute:sessions total={len(sessions)} muted={muted_count} "
            f"feedback_skipped={feedback_skipped}"
        )

    def pause(self) -> None:
        if self.paused:
            return
        try:
            with timed_step("launch:audio_playering_app_name"):
                process = audio_playering_app_name(FEEDBACK_AUDIO_PROCESSES)
            if process and not is_feedback_audio_process(process):
                with timed_step("launch:keyboard_play_pause"):
                    keyboard.send("play/pause")
                self.paused = True
        except Exception:
            _LOGGER.warning("暂停其他音频失败，继续录音", exc_info=True)

    def unmute(self) -> None:
        volumes, self._muted = self._muted, []
        unmuted_count = 0
        for volume in volumes:
            try:
                volume.SetMute(0, None)
                unmuted_count += 1
            except Exception:
                _LOGGER.debug("恢复音频会话静音状态失败", exc_info=True)
        debug_log(f"unmute:sessions total={len(volumes)} unmuted={unmuted_count}")

    def resume(self) -> None:
        # This media key toggles playback. Never send twice or for a later capture.
        if self.paused:
            self.paused = False
            try:
                keyboard.send("play/pause")
            except Exception:
                _LOGGER.warning("恢复音频播放失败", exc_info=True)
