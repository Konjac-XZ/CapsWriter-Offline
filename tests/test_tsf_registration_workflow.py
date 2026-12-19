import importlib.util
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest


SCRIPT = (
    Path(__file__).parents[1] / "native" / "tsf_speech_tip" / "manage_registration.py"
)


def _load_workflow():
    spec = importlib.util.spec_from_file_location("tsf_registration_workflow", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_build_workflow_covers_both_release_architectures_and_ctest():
    workflow = _load_workflow()

    commands = [
        workflow.command_text(command) for command in workflow.build_and_test_commands()
    ]

    assert any("--preset vs2022-x64" in command for command in commands)
    assert any("--preset x64-release" in command for command in commands)
    assert any("--test-dir build-x64 -C Release" in command for command in commands)
    assert any("--preset vs2022-x86" in command for command in commands)
    assert any("--preset x86-release" in command for command in commands)
    assert any("--test-dir build-x86 -C Release" in command for command in commands)


def test_regsvr32_commands_use_the_matching_windows_architecture():
    workflow = _load_workflow()
    x64, x86 = workflow.architectures()
    deployed = workflow.deployment_paths("test-version")

    x64_command = workflow.command_text(workflow.regsvr32_command(x64, deployed["x64"]))
    x86_command = workflow.command_text(
        workflow.regsvr32_command(x86, deployed["x86"], unregister=True)
    )

    assert r"System32\regsvr32.exe" in x64_command
    assert (
        r"CapsWriter-Offline\TSF\versions\test-version\x64\CapsWriterSpeechTip.dll"
        in x64_command
    )
    assert r"SysWOW64\regsvr32.exe" in x86_command
    assert " /u " in x86_command
    assert (
        r"CapsWriter-Offline\TSF\versions\test-version\x86\CapsWriterSpeechTip.dll"
        in x86_command
    )


def test_deployment_paths_keep_architectures_in_one_immutable_version():
    workflow = _load_workflow()

    deployed = workflow.deployment_paths("20260803-test")

    assert deployed["x64"].parent.name == "x64"
    assert deployed["x86"].parent.name == "x86"
    assert deployed["x64"].parents[1] == deployed["x86"].parents[1]
    assert deployed["x64"].parents[1].name == "20260803-test"


def test_loaded_hosts_are_informational_and_do_not_block(monkeypatch, capsys):
    workflow = _load_workflow()
    monkeypatch.setattr(
        workflow,
        "loaded_hosts",
        lambda: ["explorer.exe, 1234", "ExampleEditor.exe, 5678"],
    )

    workflow.report_loaded_hosts()

    output = capsys.readouterr().out
    assert "keep using their already-loaded DLL" in output
    assert "registration will point new processes at the new version" in output
    assert "explorer.exe, 1234" in output
    assert "Close every process" not in output


def test_mutating_registration_requires_elevation_before_reading_state(monkeypatch):
    workflow = _load_workflow()
    monkeypatch.setattr(workflow.ctypes.windll.shell32, "IsUserAnAdmin", lambda: False)
    monkeypatch.setattr(
        workflow,
        "registration_states",
        lambda: (_ for _ in ()).throw(AssertionError("registration was read")),
    )

    with pytest.raises(workflow.WorkflowError, match="Administrator privileges"):
        workflow.install(skip_build=True, dry_run=False)


def test_install_dry_run_is_read_only_and_lists_verification_step():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "install", "--dry-run"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "--preset x64-release" in result.stdout
    assert "--preset x86-release" in result.stdout
    assert "sign.cmd" in result.stdout
    assert r"CapsWriter-Offline\TSF\versions\<version-id>\x64" in result.stdout
    assert r"CapsWriter-Offline\TSF\versions\<version-id>\x86" in result.stdout
    assert "verify x64/x86 HKLM and HKCR COM paths" in result.stdout
    assert result.stdout.count("VerifyTipRegistration.exe") == 2
    assert "Close every process" not in result.stdout
    assert "Close every process" not in result.stderr


def test_machine_registration_and_legacy_override_are_distinct(monkeypatch, tmp_path):
    import winreg

    workflow = _load_workflow()
    arch = workflow.architectures()[0]
    old = tmp_path / "old.dll"
    new = tmp_path / "new.dll"
    paths = {winreg.HKEY_CURRENT_USER: old, winreg.HKEY_LOCAL_MACHINE: None}
    monkeypatch.setattr(workflow, "read_com_path", lambda arch, hive: paths[hive])
    assert workflow.read_registration(arch).registered_path == old
    paths[winreg.HKEY_LOCAL_MACHINE] = new
    state = workflow.read_registration(arch)
    assert state.machine_path == state.registered_path == new
    assert state.user_path == old


def test_migration_only_removes_legacy_keys_after_both_registrations(monkeypatch):
    workflow = _load_workflow()
    deployed = workflow.deployment_paths("20261219-1")
    arches = workflow.architectures()
    states = tuple(
        workflow.RegistrationState(a, deployed[a.name], deployed[a.name])
        for a in arches
    )
    events = []
    monkeypatch.setattr(workflow, "registration_states", lambda: states)
    monkeypatch.setattr(workflow, "profile_enabled", lambda: True)
    monkeypatch.setattr(workflow, "backup_registration", lambda _: [])
    monkeypatch.setattr(workflow, "run_command", lambda cmd: events.append(cmd[-1]))
    monkeypatch.setattr(
        workflow, "remove_user_override", lambda a: events.append(a.name)
    )
    monkeypatch.setattr(
        workflow, "verify_registered", lambda _: events.append("verified")
    )
    workflow.register_deployment(deployed)
    assert events == [deployed["x64"], deployed["x86"], "x64", "x86", "verified"]


def test_x86_failure_restores_both_views_without_running_user_dll(
    monkeypatch, tmp_path
):
    workflow = _load_workflow()
    deployed = workflow.deployment_paths("20261219-2")
    states = tuple(
        workflow.RegistrationState(a, tmp_path / a.name / "legacy.dll")
        for a in workflow.architectures()
    )
    backups = [(tmp_path / "64.reg", "/reg:64"), (tmp_path / "32.reg", "/reg:32")]
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[-1] == deployed["x86"] and "/u" not in command:
            raise workflow.WorkflowError("simulated failure")

    monkeypatch.setattr(workflow, "registration_states", lambda: states)
    monkeypatch.setattr(workflow, "profile_enabled", lambda: True)
    monkeypatch.setattr(workflow, "backup_registration", lambda _: backups)
    monkeypatch.setattr(workflow, "run_command", run)
    monkeypatch.setattr(
        workflow, "remove_user_override", lambda _: pytest.fail("premature migration")
    )
    with pytest.raises(workflow.WorkflowError, match="simulated failure"):
        workflow.register_deployment(deployed)
    assert [cmd[-1] for cmd in commands if "/u" in cmd] == [
        deployed["x86"],
        deployed["x64"],
    ]
    assert commands[-2:] == [
        ["reg.exe", "import", path, view] for path, view in backups
    ]
    assert not any("legacy.dll" in str(cmd) for cmd in commands)


def test_failed_signing_never_changes_registration(monkeypatch, tmp_path):
    workflow = _load_workflow()
    arches = tuple(
        replace(a, build_dll=tmp_path / a.name / workflow.DLL_NAME)
        for a in workflow.architectures()
    )
    for arch in arches:
        arch.build_dll.parent.mkdir()
        arch.build_dll.with_name("VerifyTipRegistration.exe").touch()
    monkeypatch.setattr(workflow, "architectures", lambda: arches)
    monkeypatch.setattr(workflow, "require_elevated", lambda: None)
    monkeypatch.setattr(workflow, "registration_states", lambda: ())
    monkeypatch.setattr(workflow, "report_loaded_hosts", lambda: None)
    monkeypatch.setattr(workflow, "deployment_id", lambda: "20261219-3")
    monkeypatch.setattr(workflow, "versions_root", lambda: tmp_path)
    monkeypatch.setattr(workflow, "prepare_deployment", lambda path: path.mkdir())
    monkeypatch.setattr(workflow, "check_permissions", lambda path: None)
    monkeypatch.setattr(workflow.shutil, "copyfile", lambda *_: None)

    def fail_signing(command):
        assert Path(command[3]).name == "sign.cmd"
        raise workflow.WorkflowError("signing failed")

    monkeypatch.setattr(workflow, "run_command", fail_signing)
    monkeypatch.setattr(
        workflow,
        "register_deployment",
        lambda _: pytest.fail("unexpected registry write"),
    )
    with pytest.raises(workflow.WorkflowError, match="signing failed"):
        workflow.install(skip_build=True, dry_run=False)


def test_restore_uses_shared_rollback_on_second_arch_failure(monkeypatch, tmp_path):
    import restore_tsf

    workflow = restore_tsf.registration
    arches = tuple(
        replace(a, build_dll=tmp_path / a.name / workflow.DLL_NAME)
        for a in workflow.architectures()
    )
    for arch in arches:
        arch.build_dll.parent.mkdir()
        arch.build_dll.write_bytes(arch.name.encode())
        arch.build_dll.with_name("VerifyTipRegistration.exe").touch()
    monkeypatch.setattr(workflow, "architectures", lambda: arches)
    monkeypatch.setattr(workflow, "require_supported_host", lambda: None)
    monkeypatch.setattr(workflow, "require_elevated", lambda: None)
    monkeypatch.setattr(workflow, "registration_states", lambda: ())
    monkeypatch.setattr(workflow, "versions_root", lambda: tmp_path)
    monkeypatch.setattr(workflow, "prepare_deployment", lambda path: path.mkdir())
    monkeypatch.setattr(workflow, "check_permissions", lambda path: None)
    monkeypatch.setattr(workflow, "report_loaded_hosts", lambda: None)
    monkeypatch.setattr(workflow, "profile_enabled", lambda: False)
    monkeypatch.setattr(workflow, "backup_registration", lambda _: [])
    calls = []

    def run(command, **kwargs):
        if len(command) > 4 and Path(command[3]).name == "sign.cmd":
            calls.append(("sign", False))
            return
        calls.append((command[-1].parent.name, "/u" in command))
        if calls[-1] == ("x86", False):
            raise workflow.WorkflowError("x86 failed")

    monkeypatch.setattr(workflow, "run_command", run)
    with pytest.raises(workflow.WorkflowError, match="x86 failed"):
        restore_tsf.main()
    assert calls == [
        ("sign", False),
        ("x64", False),
        ("x86", False),
        ("x86", True),
        ("x64", True),
    ]


def test_restore_never_stages_over_existing_registration(monkeypatch, tmp_path):
    import restore_tsf

    workflow = restore_tsf.registration
    arch = workflow.architectures()[0]
    old = workflow.RegistrationState(arch, tmp_path / "already.dll")
    monkeypatch.setattr(workflow, "require_supported_host", lambda: None)
    monkeypatch.setattr(workflow, "require_elevated", lambda: None)
    monkeypatch.setattr(workflow, "registration_states", lambda: (old,))
    monkeypatch.setattr(workflow, "stage_release", lambda: pytest.fail("staged"))
    with pytest.raises(workflow.WorkflowError, match="Existing TSF"):
        restore_tsf.main()


def test_missing_dll_allows_repair_but_blocks_uninstall(monkeypatch, tmp_path, capsys):
    workflow = _load_workflow()
    missing = tmp_path / "missing.dll"
    x64, x86 = workflow.architectures()
    states = (
        workflow.RegistrationState(x64, missing, None, missing),
        workflow.RegistrationState(x86, missing, missing),
    )
    monkeypatch.setattr(workflow, "registration_states", lambda: states)
    monkeypatch.setattr(workflow, "report_loaded_hosts", lambda: None)
    workflow.install(skip_build=True, dry_run=True)
    assert capsys.readouterr().out.count("registered DLL missing") == 2
    with pytest.raises(workflow.WorkflowError, match="Run install"):
        workflow.uninstall(dry_run=True)


def test_com_failure_after_registry_checks_triggers_rollback(monkeypatch, tmp_path):
    workflow = _load_workflow()
    paths = workflow.deployment_paths("20261219-4")
    states = tuple(
        workflow.RegistrationState(a, paths[a.name], paths[a.name])
        for a in workflow.architectures()
    )
    monkeypatch.setattr(workflow, "registration_states", lambda: states)
    monkeypatch.setattr(workflow, "profile_enabled", lambda: True)
    monkeypatch.setattr(workflow, "read_com_path", lambda a, *_: paths[a.name])
    monkeypatch.setattr(workflow, "remove_user_override", lambda _: None)
    backup = tmp_path / "before.reg"
    monkeypatch.setattr(
        workflow, "backup_registration", lambda _: [(backup, "/reg:64")]
    )
    commands = []
    monkeypatch.setattr(workflow, "run_command", lambda cmd, **kw: commands.append(cmd))
    probes = []

    def probe(cmd, **kwargs):
        probes.append(cmd)
        if cmd[-1] == paths["x86"]:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(workflow.subprocess, "run", probe)
    with pytest.raises(workflow.WorkflowError, match="x86 COM creation"):
        workflow.register_deployment(paths)
    assert [cmd[-1] for cmd in probes] == [paths["x64"], paths["x86"]]
    assert commands[-1] == ["reg.exe", "import", backup, "/reg:64"]
