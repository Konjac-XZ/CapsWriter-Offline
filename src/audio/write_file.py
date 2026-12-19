from subprocess import Popen
import wave
import numpy as np
from src.audio.pcm import pcm16
from typing import BinaryIO, Union, cast


def write_file(file: Union[Popen, wave.Wave_write], data: np.ndarray):
    if isinstance(file, Popen):
        if file.stdin is not None:
            stdin = cast(BinaryIO, file.stdin)
            remaining = memoryview(data.tobytes())
            while remaining:
                count = stdin.write(remaining)
                if not count:
                    raise BrokenPipeError("Audio encoder stopped accepting input")
                remaining = remaining[count:]
    elif isinstance(file, wave.Wave_write):
        file.writeframes(pcm16(data))
