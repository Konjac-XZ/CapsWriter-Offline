from collections.abc import Collection


def audio_playering_app_name(
    excluded_process_names: Collection[str] = (),
) -> str | None:
    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

    excluded = {name.casefold() for name in excluded_process_names}
    sessions = AudioUtilities.GetAllSessions()
    for session in sessions:
        try:
            # Ignore inactive sessions and our own feedback/keep-alive session
            # before querying its meter. A silent render stream is still active.
            if session.State != 1:
                continue
            process = session.Process
            if process is None:
                continue
            process_name = process.name()
            if process_name.casefold() in excluded:
                continue
            meter = session._ctl.QueryInterface(IAudioMeterInformation)
            if meter.GetPeakValue() > 0:
                return process_name
        except Exception:
            continue
    return None


def pause_other_audio():
    import keyboard

    keyboard.send("play/pause")


if __name__ == "__main__":
    import time

    while True:
        if process_name := audio_playering_app_name():
            print(f"Audio is currently playering by {process_name} .")
            pause_other_audio()
        else:
            print("No audio is playering.")
        time.sleep(1)
