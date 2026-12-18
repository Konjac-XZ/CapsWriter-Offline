import asyncio
from pathlib import Path
import logging

import pytest
import yaml

from src.gui_api import configuration, lexicon
from src.polish import config_cache, context_settings, llm_polish, vision_context


def test_disabled_vision_context_loop_remains_supervisable(monkeypatch):
    monkeypatch.setattr(vision_context, "is_vision_context_enabled", lambda: False)

    async def exercise() -> None:
        task = asyncio.create_task(vision_context.VisionContextService().run())
        await asyncio.sleep(0)

        assert task.done() is False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())


def test_disabled_vision_resumes_when_config_is_replaced(monkeypatch, tmp_path):
    config = tmp_path / "config" / "polish" / "vision.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("enabled: false\n", encoding="utf-8")
    monkeypatch.setattr(vision_context, "_get_root_dir", lambda: tmp_path)
    monkeypatch.setattr(vision_context, "_vision_config_mtime", None)
    monkeypatch.setattr(vision_context, "_vision_config_cache", {})

    async def exercise():
        captured = asyncio.Event()

        async def refresh():
            captured.set()

        service = vision_context.VisionContextService()
        monkeypatch.setattr(service, "refresh", refresh)
        task = asyncio.create_task(service.run())
        try:
            await asyncio.sleep(0)
            assert not captured.is_set()
            replacement = config.with_suffix(".tmp")
            replacement.write_text("enabled: true\n", encoding="utf-8")
            replacement.replace(config)
            await asyncio.wait_for(captured.wait(), timeout=2.0)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(exercise())


def test_update_lexicon_editor_text_persists_one_entry_per_line(
    monkeypatch,
    tmp_path: Path,
):
    target = tmp_path / "user_lexicon.yaml"
    monkeypatch.setattr(lexicon, "_lexicon_path", lambda: target)

    result = lexicon.update_lexicon_editor_text(
        "CVE\n\n  MQTT  \n中文术语\n", expected_revision="missing"
    )

    assert result["entry_count"] == 3
    assert result["apply_mode"] == "next_recording"
    assert lexicon.get_lexicon_editor_snapshot() == {
        "lexicon_text": "CVE\nMQTT\n中文术语",
        "lexicon_revision": result["lexicon_revision"],
    }
    assert yaml.safe_load(target.read_text(encoding="utf-8")) == {
        "words": ["CVE", "MQTT", "中文术语"]
    }


def test_lexicon_rejects_stale_or_missing_baseline(monkeypatch, tmp_path, channels):
    from src.gui_api.commands.configuration import handle_set_lexicon

    target = tmp_path / "user_lexicon.yaml"
    monkeypatch.setattr(lexicon, "_lexicon_path", lambda: target)
    target.write_text("words: [first]", encoding="utf-8")
    revision = lexicon.get_lexicon_editor_snapshot()["lexicon_revision"]
    target.write_text("words: [first, external]", encoding="utf-8")
    with pytest.raises(ValueError, match="外部更改"):
        asyncio.run(
            handle_set_lexicon(
                channels, {"text": "local", "expected_revision": revision}
            )
        )
    with pytest.raises(ValueError, match="未读取"):
        asyncio.run(handle_set_lexicon(channels, {"text": "local"}))
    assert target.read_text(encoding="utf-8") == "words: [first, external]"
    target.write_text("words: [", encoding="utf-8")
    assert lexicon.get_lexicon_editor_snapshot()["lexicon_revision"] is None


def test_asr_prompt_clear_reports_effective_default(monkeypatch):
    provider = configuration.provider_manager
    monkeypatch.setattr(provider, "active_provider", "example")
    monkeypatch.setattr(provider, "get_provider_prompt", lambda: "default")
    monkeypatch.setattr(
        provider,
        "update_provider_prompt",
        lambda provider_id, prompt: provider_id == "example" and prompt is None,
    )
    assert configuration.update_asr_prompt("example", "  ")["asr_prompt"] == "default"


def test_set_vision_context_enabled_preserves_other_settings(
    monkeypatch,
    tmp_path: Path,
):
    config_path = tmp_path / "config" / "polish" / "vision.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        "# comment\nenabled: false\ninterval_seconds: 300\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(vision_context, "_get_root_dir", lambda: tmp_path)

    assert vision_context.set_vision_context_enabled(True) is True
    assert config_path.read_text(encoding="utf-8") == (
        "# comment\nenabled: true\ninterval_seconds: 300\n"
    )


def test_native_gui_can_toggle_active_textbox_state_context(
    monkeypatch,
    tmp_path: Path,
):
    config_path = tmp_path / "polish.yaml"
    config_path.write_text(
        "active_textbox_state:\n  enabled: false\n  debug: false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(context_settings, "polish_config_path", lambda: config_path)
    monkeypatch.setattr(llm_polish, "reload_polish_config", lambda: True)

    result = configuration.update_context_setting("textbox_state", True)

    assert result == {
        "name": "textbox_state",
        "enabled": True,
        "apply_mode": "immediate",
    }
    assert context_settings.get_active_textbox_state_enabled() is True
    assert config_path.read_text(encoding="utf-8") == (
        "active_textbox_state:\n  enabled: true\n  debug: false\n"
    )


def test_native_gui_adds_active_textbox_state_setting_to_older_config(
    monkeypatch,
    tmp_path: Path,
):
    config_path = tmp_path / "polish.yaml"
    config_path.write_text("history:\n  enabled: true\n", encoding="utf-8")
    monkeypatch.setattr(context_settings, "polish_config_path", lambda: config_path)
    monkeypatch.setattr(llm_polish, "reload_polish_config", lambda: True)

    result = configuration.update_context_setting("textbox_state", True)

    assert result["enabled"] is True
    assert config_path.read_text(encoding="utf-8") == (
        "history:\n  enabled: true\n\nactive_textbox_state:\n  enabled: true\n"
    )


def test_native_gui_can_disable_vscode_workspace_context(monkeypatch, tmp_path: Path):
    config_path = tmp_path / "polish.yaml"
    config_path.write_text(
        "vscode_workspace_context:\n  enabled: true\n", encoding="utf-8"
    )
    monkeypatch.setattr(context_settings, "polish_config_path", lambda: config_path)
    monkeypatch.setattr(llm_polish, "reload_polish_config", lambda: True)

    result = configuration.update_context_setting("vscode_workspace", False)

    assert result == {
        "name": "vscode_workspace",
        "enabled": False,
        "apply_mode": "immediate",
    }
    assert context_settings.get_vscode_workspace_context_enabled() is False


def test_context_setting_rejects_readback_mismatch(monkeypatch, caplog):
    monkeypatch.setattr(
        configuration,
        "set_active_textbox_state_enabled",
        lambda _enabled: True,
    )
    monkeypatch.setattr(
        configuration,
        "get_active_textbox_state_enabled",
        lambda **_kwargs: False,
    )
    caplog.set_level(logging.INFO, logger="capswriter.gui_api.configuration")

    with pytest.raises(OSError, match="readback mismatch"):
        configuration.update_context_setting("textbox_state", True)

    assert "stage=readback" in caplog.text
    assert "requested=True persisted=False" in caplog.text


@pytest.fixture
def model_config(monkeypatch, tmp_path: Path) -> Path:
    config_path = tmp_path / "polish.yaml"
    config_path.write_text(
        "# keep this comment\nenabled: true\n"
        "model: openai/mimo-v2.5-pro\nprompt: keep me\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_cache, "get_polish_config_path", lambda: config_path)
    monkeypatch.setattr(config_cache, "_polish_config_cache", {})
    monkeypatch.setattr(config_cache, "_polish_config_mtime", None)
    monkeypatch.setattr(config_cache, "_polish_config_has_last_known_good", False)
    monkeypatch.setattr(config_cache, "_polish_config_degraded", False)
    return config_path


def test_native_gui_updates_polish_model_without_reformatting_config(model_config):
    result = configuration.update_llm_model("openai/mimo-v2.5")

    assert result == {"model": "openai/mimo-v2.5", "apply_mode": "immediate"}
    assert model_config.read_text(encoding="utf-8") == (
        "# keep this comment\nenabled: true\nmodel: openai/mimo-v2.5\nprompt: keep me\n"
    )


def test_translation_model_override_round_trips_independently(model_config, channels):
    from src.gui_api import service

    def set_model(command, model):
        result = asyncio.run(
            service._dispatch_command(channels, command, {"model": model})
        )
        assert result == {"model": model.strip(), "apply_mode": "immediate"}

    assert configuration.get_configuration_snapshot()["translation_model"] == ""
    set_model("set_translation_model", " openai/mimo-v2.5-pro ")
    set_model("set_llm_model", "openai/new-model")
    assert config_cache.reload_polish_config()
    snapshot = configuration.get_configuration_snapshot()
    assert snapshot["translation_model"] == "openai/mimo-v2.5-pro"
    assert snapshot["llm_model"] == "openai/new-model"
    set_model("set_translation_model", "openrouter/example/translator")
    assert llm_polish.get_polish_model_name() == "openai/new-model"
    assert llm_polish.get_translation_model_name() == "openrouter/example/translator"
    set_model("set_translation_model", "")
    data = yaml.safe_load(model_config.read_text(encoding="utf-8"))
    assert data["translation_model"] == ""
    assert data["model"] == "openai/new-model"
    assert data["prompt"] == "keep me"
    assert configuration.get_configuration_snapshot()["translation_model"] == ""


@pytest.mark.parametrize("model", ["bad-name", "openai/", "openai/model\nmodel: bad"])
def test_invalid_translation_model_preserves_config(model_config, model):
    original = model_config.read_bytes()
    assert not llm_polish.update_translation_model_name(model)
    assert model_config.read_bytes() == original


def test_translation_model_write_preserves_nested_keys_and_comments(model_config):
    original = (
        b"provider: litellm\r\nmodel: openai/my-model  # polish\r\n"
        b"translation_model: openai/old  # translation\r\n"
        b"nested:\r\n  translation_model: openai/old\r\n"
    )
    model_config.write_bytes(original)
    assert llm_polish.update_translation_model_name("openai/new")
    assert model_config.read_bytes() == original.replace(
        b"openai/old", b"openai/new", 1
    )


def test_translation_write_failure_keeps_previous_settings(model_config, monkeypatch):
    original = model_config.read_bytes()

    def fail_replace(*_args):
        raise OSError("write blocked")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="failed to persist"):
        configuration.update_translation_model("openai/test")
    assert model_config.read_bytes() == original
    assert llm_polish.get_translation_model_name() == ""
