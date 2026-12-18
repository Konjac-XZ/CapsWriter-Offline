# def generate_tone(freq, dur, sr=16000):
#     import numpy as np

#     t = np.linspace(0, dur, int(sr * dur), False)
#     return np.sin(2 * np.pi * freq * t)


# def generate_wav(file_path, tones):
#     import wave

#     import numpy as np

#     # 生成音调并合并
#     combined_audio = np.hstack(tones)

#     # 将音频保存为 WAV 文件
#     with wave.open(str(file_path), "w") as wf:
#         wf.setnchannels(1)  # 单声道
#         wf.setsampwidth(2)  # 2 字节（16 位）
#         wf.setframerate(16000)  # 采样率
#         # 将音频数据转换为 16 位整数格式
#         audio_int16 = (combined_audio * 32767).astype(np.int16)
#         wf.writeframes(audio_int16.tobytes())


# def play_wav(file_path, volume=0.5):
#     """
#     播放 WAV 文件
#     :param file_path: WAV 文件路径
#     :param volume: 音量增益
#     """
#     import wave

#     import numpy as np
#     import sounddevice as sd

#     try:
#         with wave.open(str(file_path), "r") as wf:
#             sr = wf.getframerate()
#             frames = wf.readframes(wf.getnframes())
#             # 将字节数据转换为 numpy 数组
#             audio_data = (
#                 np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32767
#             )
#             # 调整音量
#             audio_data = audio_data * volume
#             # 确保音频数据在合法范围内 [0, 1.0]
#             audio_data = np.clip(audio_data, 0, 1.0)
#         sd.play(audio_data, sr)
#         sd.wait()
#     except sd.PortAudioError:
#         pass

import os
import shutil
import sys
import logging
import time
import uuid
from pathlib import Path


_LOGGER = logging.getLogger("capswriter.keyboard.audio")
_BUNDLED_RECORDING_SOUNDS = {
    "start": {Path("assets/SpeechOn.mp3"), Path("assets/SpeechOn.wav")},
    "stop": {Path("assets/SpeechOff.mp3"), Path("assets/SpeechOff.wav")},
}


def _candidate_project_roots() -> list[Path]:
    roots = []
    cwd = Path.cwd()
    roots.append(cwd)
    roots.append(Path(__file__).resolve().parents[2])
    return list(dict.fromkeys(roots))


def _resolve_audio_file(file_path: Path) -> Path | None:
    path = Path(file_path)

    if path.is_absolute() and path.exists():
        return path

    name = path.name.lower()
    legacy_map = {
        "speechon.mp3": "start.mp3",
        "speechoff.mp3": "stop.mp3",
    }

    relative_candidates: list[Path] = [path]

    if path.parent == Path("."):
        relative_candidates.append(Path("assets") / path.name)

    if name in legacy_map:
        relative_candidates.append(Path("assets") / legacy_map[name])

    for root in _candidate_project_roots():
        for relative in relative_candidates:
            candidate = root / relative
            if candidate.exists():
                return candidate
    return None


def _resolve_ffplay_exe() -> str | None:
    if ffplay := shutil.which("ffplay"):
        return ffplay

    for root in _candidate_project_roots():
        for candidate in (root / "ffplay.exe", root / "bin" / "ffplay.exe"):
            if candidate.exists():
                return str(candidate)

    return None


def _fallback_beep():
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass


def _native_gui_audio_enabled() -> bool:
    return os.getenv("CAPSWRITER_GUI_PROTOCOL", "").strip() == "2"


def _emit_native_audio_cue(
    cue: str, *, feedback_id: str | None = None, volume: int = 100
) -> None:
    """Let the Native UI play preloaded feedback audio when it owns the backend."""
    from src.infra.gui_output import gui_event

    gui_event(
        "audio_cue",
        cue=cue,
        volume=volume,
        feedback_id=feedback_id or f"audio-{cue}-{uuid.uuid4().hex}",
        emitted_at=time.time(),
    )


def play_feedback_sound(
    cue: str,
    file_path: Path,
    volume_level: str = "50",
    *,
    feedback_id: str | None = None,
) -> None:
    """Play a recording cue through the active UI's lowest-latency path."""
    if not _native_gui_audio_enabled():
        play_music(file_path, volume_level)
        return
    try:
        volume = max(0, min(100, int(volume_level or "100")))
    except ValueError:
        _LOGGER.warning("无效提示音音量，跳过播放: %r", volume_level)
        return
    if volume == 0:
        return

    # Only the bundled sounds have predecoded counterparts in WinUI. Match
    # the whole path so a user's own SpeechOn.mp3 is never mistaken for one.
    bundled = _BUNDLED_RECORDING_SOUNDS.get(cue)
    if bundled is not None and file_path != Path() and file_path not in bundled:
        play_music(file_path, str(volume))
        return
    _emit_native_audio_cue(cue, feedback_id=feedback_id, volume=volume)


def play_completion_sound() -> None:
    """Play the bundled completion sound without blocking result delivery."""
    if _native_gui_audio_enabled():
        _emit_native_audio_cue("success")
        return

    sound_file = _resolve_audio_file(Path("assets/bubble.wav"))
    if sound_file is None:
        _LOGGER.warning("上屏提示音文件不存在: assets/bubble.wav")
        return

    if sys.platform == "win32":
        try:
            import winsound

            flags = winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT
            winsound.PlaySound(str(sound_file), flags)
            return
        except Exception:
            _LOGGER.exception("播放上屏提示音失败")

    play_music(sound_file, "100")


def play_music(file_path: Path, volume_level: str = "50") -> None:
    """Resolve custom paths and start ffplay off the recording worker."""
    import threading

    threading.Thread(
        target=_launch_ffplay, args=(file_path, volume_level), daemon=True
    ).start()


def _launch_ffplay(file_path: Path, volume_level: str) -> None:
    import subprocess

    resolved_file = _resolve_audio_file(file_path)
    ffplay_exe = _resolve_ffplay_exe()

    if not resolved_file:
        _LOGGER.warning("提示音文件不存在，改为系统提示音: %s", file_path)
        _fallback_beep()
        return

    if not ffplay_exe:
        _LOGGER.warning("未找到 ffplay.exe，改为系统提示音")
        _fallback_beep()
        return

    command = [
        ffplay_exe,
        "-nodisp",
        "-v",
        "quiet",
        "-volume",
        str(volume_level),
        "-autoexit",
        str(resolved_file),
    ]
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    try:
        subprocess.Popen(
            command, creationflags=subprocess.CREATE_NO_WINDOW, startupinfo=startupinfo
        )
    except FileNotFoundError:
        _LOGGER.warning("ffplay.exe 未找到，改为系统提示音")
        _fallback_beep()
    except Exception:
        _LOGGER.exception("播放提示音失败")
        _fallback_beep()


if __name__ == "__main__":
    from pathlib import Path
    from time import sleep

    # wav_file = Path.cwd() / "assets" / "start.wav"
    # tones = [generate_tone(f, d) for f, d in [(220, 0.2), (330, 0.4)]]
    # generate_wav(wav_file, tones)
    # play_wav(wav_file)
    # wav_file = Path.cwd() / "assets" / "stop.wav"
    # tones = [generate_tone(f, d) for f, d in [(330, 0.1), (220, 0.2)]]
    # generate_wav(wav_file, tones)
    # play_wav(wav_file)

    mp3_file = Path.cwd() / "assets" / "start.mp3"
    play_music(mp3_file)
    sleep(1)
    mp3_file = Path.cwd() / "assets" / "stop.mp3"
    play_music(mp3_file)
