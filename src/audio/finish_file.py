from typing import Union
from subprocess import Popen, TimeoutExpired
import wave


def finish_file(file: Union[Popen, wave.Wave_write]):
    if isinstance(file, Popen):
        try:
            if file.stdin is not None:
                file.stdin.close()
        except BrokenPipeError:
            pass
        try:
            returncode = file.wait(timeout=30)
        except TimeoutExpired:
            file.kill()
            file.wait(timeout=2)
            raise RuntimeError(
                "Audio encoder did not finish within 30 seconds"
            ) from None
        if returncode:
            raise RuntimeError(f"Audio encoder failed with exit code {returncode}")

    elif isinstance(file, wave.Wave_write):
        file.close()
