import json
import subprocess
import sys
from pathlib import Path

from scripts import regex_rules
from src.pipeline import regex_replace


def test_cli_edits_require_the_current_stage_revision(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(regex_replace, "_regex_yaml_path", tmp_path / "regex.yaml")

    assert regex_rules.main(["list", "asr"]) == 0
    initial = json.loads(capsys.readouterr().out)
    assert initial["rules"] == []

    assert (
        regex_rules.main(["add", "asr", "--pattern=(foo)", r"--replacement=\1!"]) == 0
    )
    added = json.loads(capsys.readouterr().out)
    assert added["rules"][0]["replacement"] == r"\1!"

    assert regex_rules.main(["add", "polish", "--pattern=bar"]) == 0
    capsys.readouterr()
    assert (
        regex_rules.main(
            ["update", "asr", "1", "--revision", added["revision"], "--no-ignore-case"]
        )
        == 0
    )
    updated = json.loads(capsys.readouterr().out)
    assert updated["rules"][0]["ignore_case"] is False
    assert updated["rules"][0]["replacement"] == r"\1!"

    assert (
        regex_rules.main(["delete", "asr", "1", "--revision", added["revision"]]) == 3
    )
    assert "重新运行 list" in capsys.readouterr().err
    assert (
        regex_rules.main(["delete", "asr", "1", "--revision", updated["revision"]]) == 0
    )
    assert json.loads(capsys.readouterr().out)["rules"] == []
    assert regex_replace.get_regex_rules()["polish"][0]["pattern"] == "bar"


def test_concurrent_cli_adds_are_visible_to_an_existing_process(tmp_path, monkeypatch):
    path = tmp_path / "regex.yaml"
    monkeypatch.setattr(regex_replace, "_regex_yaml_path", path)
    assert regex_replace.apply_regex_replacements("foo bar") == "foo bar"

    cli = (
        "import sys; from pathlib import Path; from scripts import regex_rules; "
        "from src.pipeline import regex_replace; "
        "regex_replace._regex_yaml_path = Path(sys.argv[1]); "
        "raise SystemExit(regex_rules.main(sys.argv[2:]))"
    )
    root = Path(__file__).resolve().parents[1]
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                cli,
                str(path),
                "add",
                "asr",
                f"--pattern={pattern}",
                f"--replacement={replacement}",
            ],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for pattern, replacement in [("foo", "x"), ("bar", "y")]
    ]
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, (stdout, stderr)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()

    assert regex_replace.apply_regex_replacements("foo bar") == "x y"
    assert (
        regex_replace.apply_regex_replacements("foo bar", stage="polish") == "foo bar"
    )
