"""Static, unique command names for the native GUI protocol."""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from types import MappingProxyType

from src.gui_api.commands import (
    configuration,
    diagnostics,
    models,
    personalization,
    recording,
    runtime,
)
from src.gui_api.protocol import Payload
from src.pipeline.channels import DictationChannels

Handler = Callable[[DictationChannels, Payload], Awaitable[object]]


def build_registry(entries: Iterable[tuple[str, Handler]]) -> Mapping[str, Handler]:
    registry: dict[str, Handler] = {}
    for name, handler in entries:
        if name in registry:
            raise ValueError(f"duplicate GUI command: {name}")
        registry[name] = handler
    return MappingProxyType(registry)


COMMANDS = build_registry(
    [
        ("shutdown", runtime.handle_shutdown),
        ("get_snapshot", runtime.handle_get_snapshot),
        ("get_last_request_result", runtime.handle_get_last_request_result),
        ("get_polish_history", runtime.handle_get_polish_history),
        ("clear_history", runtime.handle_clear_history),
        ("get_log_level", diagnostics.handle_get_log_level),
        ("set_log_level", diagnostics.handle_set_log_level),
        ("get_log_levels", diagnostics.handle_get_log_levels),
        ("set_gui_log_level", diagnostics.handle_set_gui_log_level),
        ("set_file_log_level", diagnostics.handle_set_file_log_level),
        ("inspect_tsf_dll_versions", diagnostics.handle_inspect_tsf_dll_versions),
        ("restart_outdated_tsf_hosts", diagnostics.handle_restart_outdated_tsf_hosts),
        ("set_session_constraint", configuration.handle_set_session_constraint),
        ("get_configuration", configuration.handle_get_configuration),
        ("get_regex_rules", configuration.handle_get_regex_rules),
        ("set_regex_rules", configuration.handle_set_regex_rules),
        (
            "set_recording_postprocessing",
            configuration.handle_set_recording_postprocessing,
        ),
        ("set_trim_long_pauses", configuration.handle_set_trim_long_pauses),
        ("set_asr_prompt", configuration.handle_set_asr_prompt),
        ("set_llm_prompt", configuration.handle_set_llm_prompt),
        ("set_translation_prompt", configuration.handle_set_translation_prompt),
        ("set_llm_model", configuration.handle_set_llm_model),
        ("set_translation_model", configuration.handle_set_translation_model),
        ("set_context_setting", configuration.handle_set_context_setting),
        ("set_lexicon", configuration.handle_set_lexicon),
        ("get_learned_rules", personalization.handle_get_learned_rules),
        (
            "start_personalization_learning",
            personalization.handle_start_personalization_learning,
        ),
        (
            "discard_pending_corrections",
            personalization.handle_discard_pending_corrections,
        ),
        ("get_rule_conflicts", personalization.handle_get_rule_conflicts),
        ("save_rule_conflict_edits", personalization.handle_save_rule_conflict_edits),
        ("resolve_rule_conflict", personalization.handle_resolve_rule_conflict),
        ("create_learned_rule", personalization.handle_create_learned_rule),
        ("update_learned_rule", personalization.handle_update_learned_rule),
        ("delete_learned_rule", personalization.handle_delete_learned_rule),
        ("set_learned_rule_reviewed", personalization.handle_set_learned_rule_reviewed),
        ("set_learned_rule_enabled", personalization.handle_set_learned_rule_enabled),
        ("clear_personalization", personalization.handle_clear_personalization),
        ("set_active_model", models.handle_set_active_model),
        ("set_model_mode", models.handle_set_model_mode),
        ("reload_providers", models.handle_reload_providers),
        ("set_input_device", recording.handle_set_input_device),
        ("retry_latest", recording.handle_retry_latest),
        ("get_latest_audio", recording.handle_get_latest_audio),
        ("get_latest_wav", recording.handle_get_latest_audio),
        ("abandon_current", recording.handle_abandon_current),
        ("toggle_recording", recording.handle_toggle_recording),
    ]
)
