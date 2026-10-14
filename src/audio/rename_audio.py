import re
import time
import logging
from pathlib import Path
from typing import Union

from src.infra.cosmic import Cosmic
from src.infra.config import config as Config


_LOGGER = logging.getLogger("capswriter.audio.rename")


def rename_audio(task_id, text, time_start) -> Union[Path, None]:
    # 获取旧文件名
    file_path = Path(Cosmic.audio_files.pop(task_id))

    # 确保旧文件存在
    if not file_path.exists():
        _LOGGER.warning("录音文件不存在: %s", file_path)
        return

    # 构建新文件名
    time_ymdhms = time.strftime("%Y%m%d-%H%M%S", time.localtime(time_start))
    file_stem = f"({time_ymdhms}){text[: Config.audio_name_len]}"
    file_stem = re.sub(r'[\\/:"*?<>|]', " ", file_stem)
    file_stem = re.sub(r"\r\n", " ", file_stem)

    # 重命名
    file_path_new = file_path.with_name(file_stem + file_path.suffix)
    file_path.rename(file_path_new)
    playback_path = file_path_new
    for suffix in (".mp3", ".wav"):
        trimmed = file_path.with_name(f"{file_path.stem}.trimmed{suffix}")
        if trimmed.exists():
            trimmed_new = file_path_new.with_name(
                f"{file_path_new.stem}.trimmed{suffix}"
            )
            trimmed.rename(trimmed_new)
            playback_path = trimmed_new
    # 返回新的录音文件路径
    return playback_path
