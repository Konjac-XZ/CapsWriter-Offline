import sys
import os
import tempfile
import threading
from pathlib import Path
from typing import Annotated, Mapping

import logging
import tomllib
import tomlkit
from tomlkit.items import Table
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

# 加载TOML配置文件
# When running from PyInstaller, look for config.toml next to the executable
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    # Running in PyInstaller bundle - config.toml is in the same directory as the .exe
    config_toml_path = Path(sys.executable).parent / "config.toml"
else:
    # Running as script - use relative path (src/infra/ → src/ → project root)
    config_toml_path = Path(__file__).parent.parent.parent / "config.toml"

with config_toml_path.open("rb") as file:
    loaded_config = tomllib.load(file)


def _path_from_toml(value: object) -> Path:
    if isinstance(value, Path):
        return value
    if isinstance(value, str):
        return Path(value)
    raise ValueError("must be a string path")


ConfigPath = Annotated[Path, BeforeValidator(_path_from_toml)]


class ClientConfig(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, validate_assignment=True)

    speech_recognition_shortcut: str = ""
    toggle_textbox_context_shortcut: str = ""
    threshold: float = 0.0
    trim_long_pauses: bool = True
    paste: bool = False
    restore_clipboard_after_paste: bool = False
    tsf_speech_tip_enabled: bool = False
    tsf_speech_tip_ack_timeout_ms: int = Field(default=150, ge=10)
    tsf_speech_tip_context_timeout_ms: int = Field(default=500, ge=10)
    daily_input_log_interval: int = Field(default=1000, ge=1)
    save_audio: bool = False
    save_markdown: bool = False
    audio_name_len: int = 0
    reduce_audio_files: bool = False
    trash_punc: str = ""
    mute_other_audio: bool = False
    pause_other_audio: bool = False
    shrink_automatically_to_tray: bool = False
    only_run_once: bool = False
    only_enable_microphones_when_pressed_record_shortcut: bool = False
    play_start_music: bool = False
    start_music_path: ConfigPath = Path()
    start_music_volume: str = ""
    play_stop_music: bool = False
    stop_music_path: ConfigPath = Path()
    stop_music_volume: str = ""
    show_listening_overlay: bool = True
    check_microphone_usage_by: str = ""


def _parse_client_config(section: Mapping[str, object]) -> ClientConfig:
    return ClientConfig.model_validate(section)


client_section = loaded_config.get("client")
if not isinstance(client_section, dict):
    raise TypeError("config.toml must contain a [client] table")

config = _parse_client_config(client_section)
_LOGGER = logging.getLogger("capswriter.config")
_write_lock = threading.Lock()


def save_trim_long_pauses(enabled: bool) -> bool:
    """Atomically update one TOML key before changing the effective configuration."""
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    with _write_lock:
        with config_toml_path.open(encoding="utf-8", newline="") as file:
            original = file.read()
        document = tomlkit.parse(original)
        client = document.get("client")
        if not isinstance(client, Table):
            raise ValueError("config.toml must contain a [client] table")
        client["trim_long_pauses"] = enabled
        updated = tomlkit.dumps(document)
        parsed = _parse_client_config(tomllib.loads(updated)["client"])
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                dir=config_toml_path.parent,
                prefix=f".{config_toml_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary = Path(file.name)
                file.write(updated)
                file.flush()
                os.fsync(file.fileno())
            with config_toml_path.open(encoding="utf-8", newline="") as file:
                if file.read() != original:
                    raise OSError(
                        "Configuration changed while saving; retry the update"
                    )
            os.replace(temporary, config_toml_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        config.trim_long_pauses = parsed.trim_long_pauses
        return config.trim_long_pauses


def print_config():
    """Record the effective client configuration for diagnostics."""
    _LOGGER.info(
        "当前生效的客户端配置：%s",
        {name: getattr(config, name) for name in ClientConfig.model_fields},
    )


if __name__ == "__main__":
    print_config()
