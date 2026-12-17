from pathlib import Path

from src.polish import config_cache, llm_polish


def test_polish_config_reload_keeps_last_known_good(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "polish.yaml"
    config_path.write_text("enabled: true\nprompt: first\n", encoding="utf-8")
    monkeypatch.setattr(config_cache, "get_polish_config_path", lambda: config_path)
    monkeypatch.setattr(config_cache, "_polish_config_cache", {})
    monkeypatch.setattr(config_cache, "_polish_config_mtime", None)
    monkeypatch.setattr(config_cache, "_polish_config_has_last_known_good", False)
    monkeypatch.setattr(config_cache, "_polish_config_degraded", False)

    assert llm_polish.reload_polish_config() is True
    assert llm_polish.get_polish_prompt_text() == "first"

    config_path.write_text("enabled: [", encoding="utf-8")
    assert llm_polish.reload_polish_config() is False
    assert llm_polish.get_polish_prompt_text() == "first"

    config_path.write_text("enabled: true\nprompt: recovered\n", encoding="utf-8")
    assert llm_polish.reload_polish_config() is True
    assert llm_polish.get_polish_prompt_text() == "recovered"


def test_polish_config_without_last_good_uses_default_and_degrades(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "missing.yaml"
    monkeypatch.setattr(config_cache, "get_polish_config_path", lambda: config_path)
    monkeypatch.setattr(config_cache, "_polish_config_cache", {})
    monkeypatch.setattr(config_cache, "_polish_config_mtime", None)
    monkeypatch.setattr(config_cache, "_polish_config_has_last_known_good", False)
    monkeypatch.setattr(config_cache, "_polish_config_degraded", False)

    assert llm_polish.reload_polish_config() is False
    assert llm_polish._cfg() == {}


def test_prompt_update_does_not_report_success_when_runtime_reload_fails(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "polish.yaml"
    config_path.write_text("enabled: true\nprompt: old\n", encoding="utf-8")
    monkeypatch.setattr(config_cache, "get_polish_config_path", lambda: config_path)
    monkeypatch.setattr(llm_polish, "reload_polish_config", lambda: False)

    assert llm_polish.update_polish_prompt_text("new") is False
    assert "prompt: new" in config_path.read_text(encoding="utf-8")
