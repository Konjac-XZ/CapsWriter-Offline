"""Version 2 GUI protocol surface and validation contracts."""

import asyncio

import pytest

from src.gui_api import service

V2_COMMANDS = frozenset(
    {
        "shutdown",
        "get_snapshot",
        "get_last_request_result",
        "get_log_level",
        "set_log_level",
        "get_log_levels",
        "set_gui_log_level",
        "set_file_log_level",
        "set_session_constraint",
        "get_configuration",
        "get_regex_rules",
        "set_regex_rules",
        "set_recording_postprocessing",
        "set_trim_long_pauses",
        "get_polish_history",
        "get_learned_rules",
        "start_personalization_learning",
        "discard_pending_corrections",
        "get_rule_conflicts",
        "save_rule_conflict_edits",
        "resolve_rule_conflict",
        "create_learned_rule",
        "update_learned_rule",
        "delete_learned_rule",
        "set_learned_rule_reviewed",
        "set_learned_rule_enabled",
        "clear_personalization",
        "inspect_tsf_dll_versions",
        "restart_outdated_tsf_hosts",
        "set_asr_prompt",
        "set_llm_prompt",
        "set_translation_prompt",
        "set_llm_model",
        "set_translation_model",
        "set_context_setting",
        "set_lexicon",
        "set_active_model",
        "set_input_device",
        "set_model_mode",
        "reload_providers",
        "retry_latest",
        "get_latest_audio",
        "get_latest_wav",
        "abandon_current",
        "toggle_recording",
        "clear_history",
    }
)


@pytest.mark.parametrize("name", ["get_latest_audio", "get_latest_wav"])
def test_playback_aliases_have_identical_responses(
    monkeypatch, channels, name, tmp_path
):
    path = tmp_path / "sample.wav"
    monkeypatch.setattr("src.audio.retry_cache.get_latest_playback_path", lambda: path)
    assert asyncio.run(service._dispatch_command(channels, name, {})) == {
        "path": str(path)
    }


@pytest.mark.parametrize(
    ("name", "payload", "message"),
    [
        ("not_registered", {}, "unknown GUI command: not_registered"),
        (
            "create_learned_rule",
            {"keywords": "text"},
            "avoid_values and keywords must be arrays",
        ),
        (
            "update_learned_rule",
            {"avoid_values": {}},
            "avoid_values and keywords must be arrays",
        ),
        ("set_learned_rule_reviewed", {"reviewed": 1}, "reviewed must be a boolean"),
        ("set_translation_model", {"model": None}, "model must be a string"),
        ("set_translation_model", {}, "model must be a string"),
        (
            "set_active_model",
            {"provider_id": " ", "model_id": "model"},
            "provider_id and model_id are required",
        ),
    ],
)
def test_protocol_errors_have_stable_messages(channels, name, payload, message):
    with pytest.raises(ValueError) as error:
        asyncio.run(service._dispatch_command(channels, name, payload))
    assert str(error.value) == message


def test_registry_is_complete_and_rejects_duplicate_names():
    from src.gui_api.commands import COMMANDS, build_registry

    assert service.GUI_PROTOCOL_VERSION == 2
    assert set(COMMANDS) == V2_COMMANDS
    assert COMMANDS["get_latest_audio"] is COMMANDS["get_latest_wav"]
    pair = ("shutdown", COMMANDS["shutdown"])
    with pytest.raises(ValueError, match="duplicate GUI command: shutdown"):
        build_registry([pair, pair])
