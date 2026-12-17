import asyncio
import importlib
import os

import pytest

from src.gui_api import configuration, service

client_config = importlib.import_module("src.infra.config")


def test_missing_key_defaults_on_and_explicit_false_is_preserved():
    assert client_config.ClientConfig().trim_long_pauses is True
    assert client_config.ClientConfig(trim_long_pauses=False).trim_long_pauses is False


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_setting_update_preserves_comments_and_other_values(
    monkeypatch, tmp_path, newline
):
    path = tmp_path / "config.toml"
    original = newline.join(
        [
            "# keep",
            "[client]",
            "trim_long_pauses = true # keep inline",
            "threshold = 0.3",
            "",
            "[other]",
            'name = "keep me"',
            "",
        ]
    )
    path.write_bytes(original.encode())
    monkeypatch.setattr(client_config, "config_toml_path", path)
    monkeypatch.setattr(client_config.config, "trim_long_pauses", True)
    result = configuration.update_trim_long_pauses(False)
    assert result == {"enabled": False, "apply_mode": "next_recording"}
    assert path.read_bytes().decode() == original.replace(
        "trim_long_pauses = true", "trim_long_pauses = false"
    )
    assert client_config.config.trim_long_pauses is False
    assert configuration.get_configuration_snapshot()["trim_long_pauses"] is False
    assert not list(tmp_path.glob("*.tmp"))


def test_setting_can_be_added_to_old_config(monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("# keep\n[client]\nthreshold = 0.3\n", encoding="utf-8")
    monkeypatch.setattr(client_config, "config_toml_path", path)
    monkeypatch.setattr(client_config.config, "trim_long_pauses", True)
    assert client_config.save_trim_long_pauses(False) is False
    assert "# keep\n" in path.read_text(encoding="utf-8")
    assert "trim_long_pauses = false" in path.read_text(encoding="utf-8")


def test_failed_atomic_replace_leaves_disk_and_runtime_unchanged(monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    original = b"[client]\ntrim_long_pauses = true\n"
    path.write_bytes(original)
    monkeypatch.setattr(client_config, "config_toml_path", path)
    monkeypatch.setattr(client_config.config, "trim_long_pauses", True)

    def fail(*_args):
        raise OSError("file in use")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="file in use"):
        configuration.update_trim_long_pauses(False)
    assert path.read_bytes() == original
    assert client_config.config.trim_long_pauses is True
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("value", ["false", 0, 1, None])
def test_command_rejects_non_boolean(channels, value):
    with pytest.raises(ValueError, match="boolean"):
        asyncio.run(
            service._dispatch_command(
                channels, "set_trim_long_pauses", {"enabled": value}
            )
        )


def test_command_returns_persisted_value(channels, monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[client]\n", encoding="utf-8")
    monkeypatch.setattr(client_config, "config_toml_path", path)
    monkeypatch.setattr(client_config.config, "trim_long_pauses", True)
    assert asyncio.run(
        service._dispatch_command(channels, "set_trim_long_pauses", {"enabled": False})
    ) == {"enabled": False, "apply_mode": "next_recording"}
