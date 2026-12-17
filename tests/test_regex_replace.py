import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from src.pipeline import regex_replace


@pytest.fixture
def rules_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "regex.yaml"
    monkeypatch.setattr(regex_replace, "_regex_yaml_path", path)
    monkeypatch.setattr(regex_replace, "_compiled_rules", {"asr": (), "polish": ()})
    monkeypatch.setattr(regex_replace, "_cached_signature", None)
    return path


def test_save_independent_rules_and_preserve_legacy_asr(rules_file):
    rules_file.write_text(
        "rules:\n- pattern: foo\n  replacement: asr\n", encoding="utf-8"
    )
    assert regex_replace.apply_regex_replacements("FOO", stage="asr") == "asr"
    assert regex_replace.apply_regex_replacements("FOO", stage="polish") == "FOO"

    snapshot = regex_replace.set_regex_rules(
        "polish",
        [
            {"pattern": "(foo)", "replacement": r"\1-polish", "ignore_case": False},
            {"pattern": "foo-polish", "replacement": "result"},
            {"pattern": "result", "replacement": "ignored", "enabled": False},
        ],
    )
    assert snapshot == regex_replace.get_regex_rules()
    assert snapshot["asr"][0]["pattern"] == "foo"
    assert regex_replace.apply_regex_replacements("FOO", stage="asr") == "asr"
    assert regex_replace.apply_regex_replacements("FOO foo", stage="polish") == (
        "FOO result"
    )

    regex_replace.set_regex_rules("asr", [])
    assert yaml.safe_load(rules_file.read_text(encoding="utf-8"))["asr"] == []
    assert regex_replace.apply_regex_replacements("FOO", stage="asr") == "FOO"
    assert regex_replace.apply_regex_replacements("foo", stage="polish") == "result"


@pytest.mark.parametrize("pattern, replacement", [("(", ""), ("(a)", r"\2")])
def test_invalid_rule_does_not_change_saved_or_effective_rules(
    rules_file, pattern, replacement
):
    regex_replace.set_regex_rules("asr", [{"pattern": "foo", "replacement": "bar"}])
    original = rules_file.read_bytes()

    with pytest.raises(ValueError, match="第 2 条规则"):
        regex_replace.set_regex_rules(
            "asr",
            [
                {"pattern": "foo", "replacement": "new"},
                {"pattern": pattern, "replacement": replacement},
            ],
        )
    assert rules_file.read_bytes() == original
    assert regex_replace.apply_regex_replacements("foo", stage="asr") == "bar"


def test_gui_commands_load_save_and_reject_invalid_rules(channels, rules_file):
    from src.gui_api.service import _dispatch_command

    async def scenario():
        assert await _dispatch_command(channels, "get_regex_rules", {}) == {
            "asr": [],
            "polish": [],
        }
        snapshot = await _dispatch_command(
            channels,
            "set_regex_rules",
            {
                "stage": "polish",
                "rules": [{"pattern": "(润色)结果", "replacement": r"\1"}],
            },
        )
        with pytest.raises(ValueError, match="第 1 条规则"):
            await _dispatch_command(
                channels,
                "set_regex_rules",
                {"stage": "polish", "rules": [{"pattern": "["}]},
            )
        assert await _dispatch_command(channels, "get_regex_rules", {}) == snapshot
        assert (
            regex_replace.apply_regex_replacements("润色结果", stage="polish") == "润色"
        )
        retry_payload = {
            "stage": "polish",
            "rules": [{"pattern": "(润色)结果", "replacement": r"\1"}],
            "expected_rules": [],
        }
        assert (
            await _dispatch_command(channels, "set_regex_rules", retry_payload)
            == snapshot
        )
        with pytest.raises(regex_replace.RegexRulesConflictError):
            await _dispatch_command(
                channels, "set_regex_rules", {**retry_payload, "rules": []}
            )

    asyncio.run(scenario())


def test_manual_changes_refresh_compiled_rules_and_keep_last_good(rules_file):
    def write(text: str) -> None:
        temporary = rules_file.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(rules_file)

    write("asr: [{pattern: old, replacement: first}]")
    assert regex_replace.apply_regex_replacements("old", stage="asr") == "first"

    write("asr: [{pattern: old, replacement: second}")
    assert regex_replace.apply_regex_replacements("old", stage="asr") == "first"

    write(
        "asr: [{pattern: '[', replacement: second}]\n"
        "polish: [{pattern: old, replacement: new}]"
    )
    assert regex_replace.apply_regex_replacements("old", stage="asr") == "first"
    assert regex_replace.apply_regex_replacements("old", stage="polish") == "new"

    write("asr: [{pattern: old, replacement: second}]")
    assert regex_replace.apply_regex_replacements("old", stage="asr") == "second"
    assert regex_replace.apply_regex_replacements("old", stage="polish") == "old"

    rules_file.unlink()
    assert regex_replace.apply_regex_replacements("old", stage="asr") == "old"


def test_structurally_malformed_stage_does_not_look_empty_or_allow_writes(rules_file):
    original = "asr: []\npolish: {pattern: one}"
    rules_file.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="polish"):
        regex_replace.get_regex_rules()
    with pytest.raises(ValueError, match="polish"):
        regex_replace.set_regex_rules("asr", [{"pattern": "one"}])
    assert rules_file.read_text(encoding="utf-8") == original


def test_processes_serialize_read_modify_write(rules_file):
    worker = """
import sys
import time
from pathlib import Path
from src.pipeline import regex_replace

regex_replace._regex_yaml_path = Path(sys.argv[1])

def append(rules):
    time.sleep(0.05)
    return [*rules, {"pattern": sys.argv[2], "replacement": "",
                     "enabled": True, "ignore_case": True}]

regex_replace.mutate_regex_rules("asr", append)
"""
    with (
        subprocess.Popen(
            [sys.executable, "-c", worker, str(rules_file), "one"]
        ) as first,
        subprocess.Popen(
            [sys.executable, "-c", worker, str(rules_file), "two"]
        ) as second,
    ):
        assert first.wait(timeout=15) == 0
        assert second.wait(timeout=15) == 0
    assert {rule["pattern"] for rule in regex_replace.get_regex_rules()["asr"]} == {
        "one",
        "two",
    }


@pytest.mark.parametrize("external_edit", [False, True])
def test_retry_windows_sharing_violation_rechecks_original(
    rules_file, monkeypatch, external_edit
):
    rules_file.write_text("asr: []", encoding="utf-8")
    replace = regex_replace.os.replace
    calls = 0

    def transient_failure(source, destination):
        nonlocal calls
        calls += 1
        if calls == 1:
            if external_edit:
                rules_file.write_text("asr: []\npolish: []", encoding="utf-8")
            error = OSError("sharing violation")
            setattr(error, "winerror", 32)
            raise error
        replace(source, destination)

    monkeypatch.setattr(regex_replace.os, "replace", transient_failure)
    if external_edit:
        with pytest.raises(regex_replace.RegexRulesConflictError):
            regex_replace.set_regex_rules("asr", [{"pattern": "one"}])
        assert rules_file.read_text(encoding="utf-8") == "asr: []\npolish: []"
        assert calls == 1
    else:
        snapshot = regex_replace.set_regex_rules("asr", [{"pattern": "one"}])
        assert snapshot["asr"][0]["pattern"] == "one"
        assert calls == 2
