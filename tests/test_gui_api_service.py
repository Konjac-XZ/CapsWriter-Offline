import asyncio
import io
import os
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, cast

import pytest

from src.gui_api import service
from src.gui_api.commands import (
    configuration,
    diagnostics,
    personalization,
    recording,
    runtime,
)
from src.gui_api.commands import (
    models as model_commands,
)
from src.infra.daily_input_stats import DailyInputUsage
from src.pipeline.dictation import LastResult
from src.provider.domain import InputMode, ModelRef


class _ProviderManager:
    def __init__(self):
        self.selected = ModelRef("provider-a", "model-a")

    def get_active_model(self):
        return SimpleNamespace(
            ref=self.selected,
            provider_name="Provider A",
            model_name="Model A",
            input_mode=InputMode.LIVE_AUDIO,
            input_modes=frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
            incremental_output=True,
        )

    def list_models(self):
        return [
            {
                "ref": ModelRef("provider-a", "model-a"),
                "provider_name": "Provider A",
                "name": "Model A",
                "label": "Model A · Provider A",
                "input_modes": frozenset({InputMode.FILE_UPLOAD, InputMode.LIVE_AUDIO}),
                "incremental_output": True,
                "active": True,
            }
        ]

    def get_model_mode(self, _ref):
        return InputMode.LIVE_AUDIO

    def get_model_final_redecode(self, _ref):
        return None

    def set_active_model(self, ref):
        self.selected = ref
        return True

    def set_model_mode(self, _ref, _mode, *, final_redecode=None):
        return True


def test_build_service_snapshot_is_versioned_and_content_free(channels, monkeypatch):
    monkeypatch.setattr(model_commands, "provider_manager", _ProviderManager())
    monkeypatch.setattr(
        runtime, "get_today_input_usage", lambda: DailyInputUsage(1234, 120.0, 85.0, 7)
    )
    monkeypatch.setattr(runtime, "get_latest_audio_levels", lambda: (-30.2, -4.2))
    channels.dictation.latest = LastResult(
        metrics={
            "transcription_speed_ratio": 2.5,
            "transcription_ttft_ms": 410.0,
            "polish_elapsed_ms": 820.0,
            "polish_ttft_ms": 230.0,
        },
    )
    monkeypatch.setattr(runtime, "read_session_constraint", lambda: "保持简短")
    monkeypatch.setattr(
        runtime,
        "get_input_device_snapshot",
        lambda: [{"id": "", "name": "跟随默认", "selected": True}],
    )
    monkeypatch.setattr(
        runtime,
        "get_active_input_device_name",
        lambda: "USB Microphone (USB Condenser Microphone)",
    )
    monkeypatch.setattr(
        runtime,
        "get_reflection_status_snapshot",
        lambda: {"enabled": True, "phase": "idle"},
    )
    monkeypatch.setattr(
        runtime,
        "get_tsf_speech_tip_bridge",
        lambda: SimpleNamespace(
            get_status_snapshot=lambda: {
                "enabled": True,
                "client_count": 1,
                "composition": {"active": False},
            }
        ),
    )

    snapshot = runtime.build_service_snapshot(channels)

    active_model = cast(dict[str, Any], snapshot["active_model"])
    models = cast(list[dict[str, Any]], snapshot["models"])
    assert snapshot["protocol_version"] == 2
    assert active_model["provider_id"] == "provider-a"
    assert models[0]["input_mode"] == "live_audio"
    assert snapshot["daily_input_count"] == 1234
    assert snapshot["daily_delivery_count"] == 7
    assert snapshot["daily_audio_duration_seconds"] == 120.0
    assert snapshot["daily_submitted_audio_duration_seconds"] == 85.0
    assert snapshot["daily_input_density"] == 617.0
    assert snapshot["latest_audio_levels"] == {
        "average_dbfs": -30.2,
        "peak_dbfs": -4.2,
    }
    assert snapshot["latest_request_metrics"] == {
        "transcription_speed_ratio": 2.5,
        "transcription_ttft_ms": 410.0,
        "polish_elapsed_ms": 820.0,
        "polish_ttft_ms": 230.0,
    }
    assert snapshot["session_constraint"] == "保持简短"
    assert snapshot["active_input_device_name"] == (
        "USB Microphone (USB Condenser Microphone)"
    )
    assert cast(list[dict[str, Any]], snapshot["input_devices"])[0]["selected"] is True
    assert "api_key" not in repr(snapshot).casefold()


def test_set_model_mode_updates_both_snapshots_atomically(
    channels, monkeypatch, tmp_path
):
    from src.provider.provider_config import ProviderManager

    providers = tmp_path / "providers"
    providers.mkdir()
    (providers / "qwen.yaml").write_text(
        "name: Qwen\ntype: qwen-audio\nmodels:\n  one:\n    modes: [file_upload, live_audio]\n",
        encoding="utf-8",
    )
    manager = ProviderManager(providers)
    monkeypatch.setattr(model_commands, "provider_manager", manager)
    payload = {"provider_id": "qwen", "model_id": "one", "mode": "live_audio"}
    for value in (True, False):
        result = asyncio.run(
            service._dispatch_command(
                channels, "set_model_mode", {**payload, "final_redecode": value}
            )
        )
        assert result == {
            "model": "qwen/one",
            "mode": "live_audio",
            "apply_mode": "next_recording",
        }
        manager.load_providers()
        active, models = model_commands.model_snapshot()
        assert active and active["final_redecode"] is value
        assert models[0]["final_redecode"] is value
    for invalid in ("false", 1, None):
        with pytest.raises(ValueError, match="final_redecode must be a boolean"):
            asyncio.run(
                service._dispatch_command(
                    channels, "set_model_mode", {**payload, "final_redecode": invalid}
                )
            )
    asyncio.run(
        service._dispatch_command(
            channels, "set_model_mode", {**payload, "mode": "file_upload"}
        )
    )
    assert manager.resolve_model().input_mode is InputMode.FILE_UPLOAD


def test_set_session_constraint_returns_persisted_value(channels, monkeypatch):
    stored = {"value": ""}
    monkeypatch.setattr(
        configuration,
        "write_session_constraint",
        lambda text: stored.__setitem__("value", text.strip()),
    )
    monkeypatch.setattr(
        configuration, "read_session_constraint", lambda: stored["value"]
    )

    result = asyncio.run(
        service._dispatch_command(
            channels, "set_session_constraint", {"text": "  只输出一句  "}
        )
    )

    assert result == {"session_constraint": "只输出一句"}


def test_set_input_device_returns_immediate_snapshot(channels, monkeypatch):
    devices = [{"id": "mic", "name": "USB Mic", "selected": True}]
    monkeypatch.setattr(recording, "set_input_device", lambda device_id: devices)

    result = asyncio.run(
        service._dispatch_command(channels, "set_input_device", {"device_id": "mic"})
    )

    assert result == {"input_devices": devices, "apply_mode": "immediate"}


def test_get_last_request_result_is_loaded_on_demand(channels, monkeypatch):
    monkeypatch.setattr(
        runtime, "get_last_request_result", lambda _channels: "最终恢复文本"
    )

    result = asyncio.run(
        service._dispatch_command(channels, "get_last_request_result", {})
    )

    assert result == {"text": "最终恢复文本"}


def test_get_latest_audio_returns_archive_path(channels, monkeypatch, tmp_path):
    recording = tmp_path / "recording.mp3"
    recording.write_bytes(b"audio")
    monkeypatch.setattr(
        "src.audio.retry_cache.get_latest_audio_path", lambda: recording
    )

    result = asyncio.run(service._dispatch_command(channels, "get_latest_audio", {}))

    assert result == {"path": str(recording)}


def test_toggle_recording_ignores_unconfigured_native_shortcut(channels, monkeypatch):
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.native_record_shortcut_matches",
        lambda shortcut: shortcut == "f13",
    )
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.launch_task",
        lambda: pytest.fail("mismatched shortcut must not start recording"),
    )

    result = asyncio.run(
        service._dispatch_command(channels, "toggle_recording", {"shortcut": "f15"})
    )

    assert cast(dict[str, object], result)["accepted"] is False


@pytest.mark.parametrize("observed", [8500, 10001, float("nan"), None, "now"])
def test_expired_recording_edge_is_not_queued(channels, monkeypatch, observed):
    monkeypatch.setattr(recording, "time", SimpleNamespace(perf_counter=lambda: 10.0))
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.native_record_shortcut_matches", lambda _: True
    )
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.queue_recording_action",
        lambda _: pytest.fail("invalid edge queued"),
    )
    result = asyncio.run(
        recording.handle_toggle_recording(
            channels, {"shortcut": "f15", "observed_monotonic_ms": observed}
        )
    )
    assert result == {"accepted": False, "expired": True}


def test_recording_edge_expires_in_worker_queue(channels, monkeypatch):
    now = 10.0
    callbacks = []
    monkeypatch.setattr(recording, "time", SimpleNamespace(perf_counter=lambda: now))
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.native_record_shortcut_matches", lambda _: True
    )
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.queue_recording_action", callbacks.append
    )
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.toggle_recording",
        lambda *args, **kwargs: pytest.fail("stale recording edge applied"),
    )
    result = asyncio.run(
        recording.handle_toggle_recording(
            channels, {"shortcut": "f15", "observed_monotonic_ms": 9900}
        )
    )
    assert result == {"accepted": True, "queued": True}
    now += 1.5
    callbacks.pop()()


def test_duplicate_or_reordered_native_hotkeys_cannot_start_recording_twice(
    channels, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.native_record_shortcut_matches", lambda _: True
    )
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.queue_recording_action", calls.append
    )
    for sequence in [9, 9, 8]:
        asyncio.run(
            recording.handle_toggle_recording(
                channels, {"shortcut": "f15", "recording_sequence": sequence}
            )
        )
    assert len(calls) == 1


def test_stop_cannot_start_recording_after_queued_start_expires(channels, monkeypatch):
    now = 10.0
    work = []
    applied = []

    def enqueue(callback):
        future = Future()
        work.append((callback, future))
        return future

    monkeypatch.setattr(recording, "time", SimpleNamespace(perf_counter=lambda: now))
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.native_record_shortcut_matches", lambda _: True
    )
    monkeypatch.setattr("src.keyboard.shortcut_handler.queue_recording_action", enqueue)
    monkeypatch.setattr(
        "src.keyboard.shortcut_handler.toggle_recording",
        lambda mode, **kwargs: applied.append(kwargs["target_active"]),
    )
    for sequence in [1, 2]:
        command = {"shortcut": "f15", "recording_sequence": sequence}
        asyncio.run(recording.handle_toggle_recording(channels, command))
        now += 0.8
    assert len(work) == 2
    for callback, future in work:
        callback()
        future.set_result(None)
    assert not applied


def test_last_request_result_prefers_live_text_and_falls_back_to_history(
    channels,
    monkeypatch,
):
    channels.dictation.latest = LastResult("投递失败的结果")
    monkeypatch.setattr(
        runtime,
        "load_finalized_history",
        lambda: (_ for _ in ()).throw(AssertionError("history should not be read")),
    )

    assert runtime.get_last_request_result(channels) == "投递失败的结果"

    channels.dictation.latest = LastResult()
    monkeypatch.setattr(
        runtime,
        "load_finalized_history",
        lambda: [SimpleNamespace(original_text="重启前的最后结果")],
    )

    assert runtime.get_last_request_result(channels) == "重启前的最后结果"


def test_log_level_commands_return_confirmed_runtime_value(channels, monkeypatch):
    current = {"gui_level": "DEBUG", "file_level": "INFO"}
    monkeypatch.setattr(
        diagnostics, "get_runtime_gui_log_level", lambda: current["gui_level"]
    )
    monkeypatch.setattr(
        diagnostics, "get_runtime_file_log_level", lambda: current["file_level"]
    )
    monkeypatch.setattr(diagnostics, "get_runtime_log_level", lambda: current["level"])

    def set_level(level: str) -> str:
        normalized = level.strip().upper()
        current["level"] = normalized
        current["gui_level"] = normalized
        current["file_level"] = normalized
        return normalized

    monkeypatch.setattr(diagnostics, "set_runtime_log_level", set_level)
    monkeypatch.setattr(
        diagnostics,
        "set_runtime_gui_log_level",
        lambda level: (
            current.__setitem__("gui_level", level.strip().upper())
            or current["gui_level"]
        ),
    )
    monkeypatch.setattr(
        diagnostics,
        "set_runtime_file_log_level",
        lambda level: (
            current.__setitem__("file_level", level.strip().upper())
            or current["file_level"]
        ),
    )

    current["level"] = current["file_level"]

    assert asyncio.run(service._dispatch_command(channels, "get_log_level", {})) == {
        "level": "INFO"
    }
    assert asyncio.run(
        service._dispatch_command(channels, "set_log_level", {"level": "trace"})
    ) == {"level": "TRACE"}
    assert asyncio.run(service._dispatch_command(channels, "get_log_level", {})) == {
        "level": "TRACE"
    }
    assert asyncio.run(service._dispatch_command(channels, "get_log_levels", {})) == {
        "gui_level": "TRACE",
        "file_level": "TRACE",
    }
    assert asyncio.run(
        service._dispatch_command(channels, "set_gui_log_level", {"level": "debug"})
    ) == {"level": "DEBUG"}
    assert asyncio.run(
        service._dispatch_command(channels, "set_file_log_level", {"level": "warning"})
    ) == {"level": "WARNING"}
    assert asyncio.run(service._dispatch_command(channels, "get_log_levels", {})) == {
        "gui_level": "DEBUG",
        "file_level": "WARNING",
    }


def test_get_learned_rules_is_loaded_on_demand(channels, monkeypatch):
    expected = {
        "total": 1,
        "items": [{"preferred_value": "TypeScript", "status": "active"}],
    }
    monkeypatch.setattr(
        personalization,
        "get_learned_rules_snapshot",
        lambda **kwargs: expected | kwargs,
    )

    result = asyncio.run(
        service._dispatch_command(
            channels,
            "get_learned_rules",
            {
                "limit": 30,
                "offset": 60,
                "status": "active",
                "review": "unreviewed",
                "sort": "updated_desc",
                "query": "Type Script",
            },
        )
    )

    assert result == expected | {
        "limit": 30,
        "offset": 60,
        "status": "active",
        "review": "unreviewed",
        "sort": "updated_desc",
        "query": "Type Script",
    }


def test_start_personalization_learning_is_dispatched(channels, monkeypatch):
    monkeypatch.setattr(
        personalization,
        "request_manual_reflection",
        lambda: {"accepted": True, "queued": False},
    )

    result = asyncio.run(
        service._dispatch_command(channels, "start_personalization_learning", {})
    )

    assert result == {"accepted": True, "queued": False}


def test_learned_preference_edit_commands_are_dispatched(channels, monkeypatch):
    calls = []
    monkeypatch.setattr(
        personalization,
        "create_learned_rule",
        lambda **kwargs: calls.append(("create", kwargs)) or 9,
    )
    monkeypatch.setattr(
        personalization,
        "update_learned_rule",
        lambda **kwargs: calls.append(("update", kwargs)),
    )
    monkeypatch.setattr(
        personalization,
        "delete_learned_rule",
        lambda rule_id: calls.append(("delete", rule_id)) or True,
    )
    monkeypatch.setattr(
        personalization,
        "set_learned_rule_reviewed",
        lambda rule_id, reviewed: calls.append(("review", rule_id, reviewed)),
    )
    monkeypatch.setattr(
        personalization,
        "clear_personalization_data",
        lambda: {"corrections": 3, "rules": 2, "reflection_runs": 1},
    )

    created = asyncio.run(
        service._dispatch_command(
            channels,
            "create_learned_rule",
            {
                "preferred_value": "CapsWriter",
                "avoid_values": ["Caps Writer"],
                "keywords": ["Caps Writer"],
                "status": "active",
            },
        )
    )
    updated = asyncio.run(
        service._dispatch_command(
            channels,
            "update_learned_rule",
            {
                "rule_id": 7,
                "preferred_value": "TypeScript",
                "avoid_values": ["Type Script"],
                "keywords": ["Type Script"],
                "status": "active",
            },
        )
    )
    deleted = asyncio.run(
        service._dispatch_command(channels, "delete_learned_rule", {"rule_id": 7})
    )
    reviewed = asyncio.run(
        service._dispatch_command(
            channels,
            "set_learned_rule_reviewed",
            {"rule_id": 7, "reviewed": True},
        )
    )
    cleared = asyncio.run(
        service._dispatch_command(channels, "clear_personalization", {})
    )

    assert created == {"created": 9}
    assert calls[0][0] == "create"
    assert calls[0][1]["preferred_value"] == "CapsWriter"
    assert updated == {"updated": 7}
    assert calls[1][0] == "update"
    assert calls[1][1]["preferred_value"] == "TypeScript"
    assert deleted == {"deleted": 7}
    assert calls[2] == ("delete", 7)
    assert reviewed == {"updated": 7, "user_reviewed": True}
    assert calls[3] == ("review", 7, True)
    assert cleared == {"corrections": 3, "rules": 2, "reflection_runs": 1}

    with pytest.raises(ValueError, match="boolean"):
        asyncio.run(
            service._dispatch_command(
                channels,
                "set_learned_rule_reviewed",
                {"rule_id": 7, "reviewed": "true"},
            )
        )


def test_discard_pending_corrections_command(channels, monkeypatch):
    monkeypatch.setattr(
        personalization, "discard_pending_corrections", lambda: {"discarded": 7}
    )
    assert asyncio.run(
        service._dispatch_command(channels, "discard_pending_corrections", {})
    ) == {"discarded": 7}


def test_rule_conflict_commands_are_dispatched(channels, monkeypatch):
    calls: list[tuple[int, str]] = []
    saved: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        personalization,
        "get_pending_rule_conflicts",
        lambda: [{"new_rule": {"id": 4}, "old_rules": [{"id": 2}]}],
    )
    monkeypatch.setattr(
        personalization,
        "resolve_rule_conflict",
        lambda rule_id, action: calls.append((rule_id, action)),
    )
    monkeypatch.setattr(
        personalization,
        "save_rule_conflict_edits",
        lambda *args: saved.append(args),
    )
    result = asyncio.run(service._dispatch_command(channels, "get_rule_conflicts", {}))
    resolved = asyncio.run(
        service._dispatch_command(
            channels, "resolve_rule_conflict", {"rule_id": 4, "action": "use_new"}
        )
    )
    assert result == {"items": [{"new_rule": {"id": 4}, "old_rules": [{"id": 2}]}]}
    assert resolved == {"resolved": 4}
    assert calls == [(4, "use_new")]
    edit = {
        "id": 4,
        "updated_at": 123.5,
        "preferred_value": "new",
        "avoid_values": ["old"],
        "keywords": ["trigger"],
    }
    result = asyncio.run(
        service._dispatch_command(
            channels,
            "save_rule_conflict_edits",
            {"rule_id": 4, "new_rule": edit, "old_rules": [{**edit, "id": 2}]},
        )
    )
    assert result == {"saved": 4}
    assert saved[0][0] == 4
    assert saved[0][1] == personalization.RuleConflictEdit(
        4, 123.5, "new", ("old",), ("trigger",)
    )
    assert saved[0][2] == [
        personalization.RuleConflictEdit(2, 123.5, "new", ("old",), ("trigger",))
    ]
    with pytest.raises(ValueError, match="invalid conflict rule fields"):
        asyncio.run(
            service._dispatch_command(
                channels,
                "save_rule_conflict_edits",
                {
                    "rule_id": 4,
                    "new_rule": {**edit, "keywords": "trigger"},
                    "old_rules": [],
                },
            )
        )


def test_rule_enabled_command_returns_conflict_status(channels, monkeypatch):
    calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        personalization,
        "set_learned_rule_enabled",
        lambda rule_id, enabled: calls.append((rule_id, enabled)) or "pending_conflict",
    )
    result = asyncio.run(
        service._dispatch_command(
            channels, "set_learned_rule_enabled", {"rule_id": 7, "enabled": True}
        )
    )
    assert result == {"updated": 7, "status": "pending_conflict"}
    assert calls == [(7, True)]
    with pytest.raises(ValueError, match="invalid rule enabled request"):
        asyncio.run(
            service._dispatch_command(
                channels, "set_learned_rule_enabled", {"rule_id": 7, "enabled": "true"}
            )
        )


def test_tsf_dll_inspection_is_loaded_on_demand(channels, monkeypatch):
    expected = {
        "latest": {"version": "20260809-build", "dlls": {}},
        "hosts": [{"process_name": "explorer.exe", "status": "latest"}],
        "warnings": [],
        "latest_count": 1,
        "old_count": 0,
        "restartable_old_count": 0,
        "unknown_count": 0,
    }
    calls = []

    def inspect(*, exclude_pid):
        calls.append(exclude_pid)
        return expected

    monkeypatch.setattr(diagnostics, "inspect_tsf_dll_versions", inspect)

    result = asyncio.run(
        service._dispatch_command(
            channels, "inspect_tsf_dll_versions", {"exclude_pid": 42}
        )
    )

    assert result == expected
    assert calls == [42]


def test_tsf_outdated_host_restart_excludes_requesting_winui(channels, monkeypatch):
    expected = {
        "terminated": ["Typora.exe"],
        "relaunched": ["Typora.exe"],
        "failed": [],
        "warnings": [],
    }
    calls = []

    def restart(*, exclude_pid):
        calls.append(exclude_pid)
        return expected

    monkeypatch.setattr(diagnostics, "restart_outdated_tsf_hosts", restart)

    result = asyncio.run(
        service._dispatch_command(
            channels, "restart_outdated_tsf_hosts", {"exclude_pid": 42}
        )
    )

    assert result == expected
    assert calls == [42]


def test_command_loop_emits_correlated_result(channels, monkeypatch):
    events = []
    monkeypatch.setattr(service.Config, "translation_shortcut_enabled", False)
    monkeypatch.setenv(service.GUI_PROTOCOL_ENV, "2")
    monkeypatch.setattr(
        service.sys,
        "stdin",
        io.StringIO(
            'CW_COMMAND:{"protocol_version":2,"request_id":"abc","command":"get_snapshot"}\n'
        ),
    )
    monkeypatch.setattr(
        service, "gui_event", lambda event, **payload: events.append((event, payload))
    )
    monkeypatch.setattr(
        runtime, "build_service_snapshot", lambda _channels: {"protocol_version": 2}
    )

    with pytest.raises(RuntimeError, match="owner channel closed"):
        asyncio.run(service.run_gui_command_loop(channels))

    assert events[0] == (
        "protocol_hello",
        {
            "protocol_version": 2,
            "process_id": os.getpid(),
            "translation_shortcut_enabled": False,
        },
    )
    assert events[1][0] == "command_result"
    assert events[1][1]["request_id"] == "abc"
    assert events[1][1]["ok"] is True


def test_device_change_wakes_snapshot_publisher(channels, monkeypatch):
    monkeypatch.setenv(service.GUI_PROTOCOL_ENV, "2")
    monkeypatch.setattr(
        service.sys,
        "stdin",
        io.StringIO(
            'CW_COMMAND:{"protocol_version":2,"request_id":"dev",'
            '"command":"set_input_device","device_id":"a"}\n'
        ),
    )
    monkeypatch.setattr(recording, "set_input_device", lambda _device: [])
    monkeypatch.setattr(service, "gui_event", lambda *args, **kwargs: None)
    refresh = asyncio.Event()
    with pytest.raises(RuntimeError, match="owner channel closed"):
        asyncio.run(service.run_gui_command_loop(channels, snapshot_refresh=refresh))
    assert refresh.is_set()


def test_snapshot_refresh_republishes_unchanged_state_and_recovers(
    channels, monkeypatch
):
    monkeypatch.setenv(service.GUI_PROTOCOL_ENV, "2")
    stable = {"device": "a"}
    snapshots = iter([stable, stable, None, stable])

    def build(_channels):
        state = next(snapshots)
        if state is None:
            raise OSError("temporary")
        return state

    monkeypatch.setattr(runtime, "build_service_snapshot", build)

    async def scenario():
        refresh = asyncio.Event()
        frames = asyncio.Queue()

        def emit(event, **payload):
            frames.put_nowait((event, payload))

        monkeypatch.setattr(service, "gui_event", emit)
        publisher = asyncio.create_task(
            service.publish_gui_snapshots(channels, 0.5, refresh=refresh)
        )
        try:
            frame = ("service_snapshot", {"snapshot": stable})
            assert await frames.get() == frame
            refresh.set()
            assert await frames.get() == frame
            refresh.set()
            assert (await frames.get())[0] == "service_snapshot_error"
            assert await frames.get() == frame
        finally:
            publisher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await publisher

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_command_loop_rejects_unknown_protocol_version(channels, monkeypatch):
    events = []
    monkeypatch.setenv(service.GUI_PROTOCOL_ENV, "2")
    monkeypatch.setattr(
        service.sys,
        "stdin",
        io.StringIO(
            'CW_COMMAND:{"protocol_version":1,"request_id":"old","command":"get_snapshot"}\n'
        ),
    )
    monkeypatch.setattr(
        service, "gui_event", lambda event, **payload: events.append((event, payload))
    )

    with pytest.raises(RuntimeError, match="owner channel closed"):
        asyncio.run(service.run_gui_command_loop(channels))

    assert events[1][0] == "command_result"
    assert events[1][1]["request_id"] == "old"
    assert events[1][1]["ok"] is False
    assert events[1][1]["error"]["type"] == "ValueError"


def test_command_loop_tolerates_bom_on_first_v2_command(channels, monkeypatch):
    events = []
    monkeypatch.setenv(service.GUI_PROTOCOL_ENV, "2")
    monkeypatch.setattr(
        service.sys,
        "stdin",
        io.StringIO(
            '\ufeffCW_COMMAND:{"protocol_version":2,"request_id":"bom",'
            '"command":"get_log_level"}\n'
        ),
    )
    monkeypatch.setattr(
        service, "gui_event", lambda event, **payload: events.append((event, payload))
    )

    with pytest.raises(RuntimeError, match="owner channel closed"):
        asyncio.run(service.run_gui_command_loop(channels))

    assert events[1][0] == "command_result"
    assert events[1][1]["request_id"] == "bom"
    assert events[1][1]["ok"] is True
    assert events[1][1]["result"]["level"] in {
        "TRACE",
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    }


def test_reload_providers_rejects_active_recording(channels, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(channels, "capture", SimpleNamespace(active=True))

    try:
        asyncio.run(service._dispatch_command(channels, "reload_providers", {}))
    except RuntimeError as exception:
        assert "正在录音或识别" in str(exception)
    else:
        raise AssertionError("reload_providers should reject an active recording")
