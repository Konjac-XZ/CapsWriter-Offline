from types import SimpleNamespace

from src.gui_api import tsf_versions


def test_tsf_inspection_adapter_serializes_existing_inspector(monkeypatch):
    latest = SimpleNamespace(
        version="20260809-latest",
    )
    loaded = [
        SimpleNamespace(
            pid=10,
            process_name="latest.exe",
            status="latest",
        ),
        SimpleNamespace(
            pid=11,
            process_name="LATEST.EXE",
            status="latest",
        ),
        SimpleNamespace(
            pid=20,
            process_name="old.exe",
            status="old",
        ),
    ]
    monkeypatch.setattr(tsf_versions, "find_latest_deployment", lambda: latest)
    monkeypatch.setattr(
        tsf_versions,
        "iter_loaded_dlls",
        lambda _latest: (loaded, ["PID 30: access denied"]),
    )

    result = tsf_versions.inspect_tsf_dll_versions(exclude_pid=20)

    assert result["latest"]["version"] == "20260809-latest"
    assert len(result["hosts"]) == 2
    assert result["hosts"][1]["status"] == "old"
    assert result["latest_count"] == 1
    assert result["old_count"] == 1
    assert result["restartable_old_count"] == 0
    assert result["unknown_count"] == 0
    assert result["warnings"] == ["PID 30: access denied"]


def test_restart_outdated_hosts_kills_only_old_non_requester_and_relaunches(
    monkeypatch, tmp_path
):
    executable = tmp_path / "Typora.exe"
    executable.touch()
    latest = SimpleNamespace(version="20260809-latest")
    loaded = [
        SimpleNamespace(pid=10, process_name="latest.exe", status="latest"),
        SimpleNamespace(pid=20, process_name="CapsWriter.WinUI.exe", status="old"),
        SimpleNamespace(pid=30, process_name="Typora.exe", status="old"),
    ]
    killed = []
    launched = []

    class FakeProcess:
        def __init__(self, pid):
            self.pid = pid

        def exe(self):
            assert self.pid == 30
            return str(executable)

        def kill(self):
            killed.append(self.pid)

        def wait(self, timeout):
            assert timeout == 3.0

    monkeypatch.setattr(tsf_versions, "find_latest_deployment", lambda: latest)
    monkeypatch.setattr(
        tsf_versions,
        "iter_loaded_dlls",
        lambda _latest: (loaded, []),
    )
    monkeypatch.setattr(tsf_versions.psutil, "Process", FakeProcess)
    monkeypatch.setattr(tsf_versions, "_is_executable_running", lambda _path: False)
    monkeypatch.setattr(tsf_versions.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        tsf_versions.subprocess,
        "Popen",
        lambda command, **kwargs: launched.append((command, kwargs)),
    )

    result = tsf_versions.restart_outdated_tsf_hosts(exclude_pid=20)

    assert killed == [30]
    assert result["terminated"] == ["Typora.exe"]
    assert result["relaunched"] == ["Typora.exe"]
    assert result["failed"] == []
    assert launched[0][0] == [str(executable)]


def test_restart_outdated_hosts_does_not_duplicate_auto_relaunched_application(
    monkeypatch, tmp_path
):
    executable = tmp_path / "Obsidian.exe"
    executable.touch()
    latest = SimpleNamespace(version="20260809-latest")
    loaded = [SimpleNamespace(pid=30, process_name="Obsidian.exe", status="old")]

    class FakeProcess:
        def __init__(self, _pid):
            pass

        def exe(self):
            return str(executable)

        def kill(self):
            pass

        def wait(self, timeout):
            assert timeout == 3.0

    monkeypatch.setattr(tsf_versions, "find_latest_deployment", lambda: latest)
    monkeypatch.setattr(
        tsf_versions,
        "iter_loaded_dlls",
        lambda _latest: (loaded, []),
    )
    monkeypatch.setattr(tsf_versions.psutil, "Process", FakeProcess)
    monkeypatch.setattr(tsf_versions, "_is_executable_running", lambda _path: True)
    monkeypatch.setattr(tsf_versions.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        tsf_versions.subprocess,
        "Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("duplicate launch")
        ),
    )

    result = tsf_versions.restart_outdated_tsf_hosts(exclude_pid=20)

    assert result["terminated"] == ["Obsidian.exe"]
    assert result["relaunched"] == []
    assert result["failed"] == []
