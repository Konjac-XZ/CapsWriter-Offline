"""On-demand adapter for the existing TSF loaded-DLL inspection tooling."""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import psutil

from native.tsf_speech_tip.check_loaded_versions import (
    find_latest_deployment,
    iter_loaded_dlls,
)


class _LatestDeploymentResult(TypedDict):
    version: str


class _TsfHostResult(TypedDict):
    process_name: str
    status: str


class TsfDllInspectionResult(TypedDict):
    latest: _LatestDeploymentResult
    hosts: list[_TsfHostResult]
    warnings: list[str]
    latest_count: int
    old_count: int
    restartable_old_count: int
    unknown_count: int


class TsfHostRestartResult(TypedDict):
    terminated: list[str]
    relaunched: list[str]
    failed: list[str]
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class _RestartTarget:
    pid: int
    process_name: str
    executable: Path


def _unique_names(names: list[str]) -> list[str]:
    unique: dict[str, str] = {}
    for name in names:
        unique.setdefault(name.casefold(), name)
    return sorted(unique.values(), key=str.casefold)


def _is_executable_running(executable: Path) -> bool:
    expected = os.path.normcase(os.fspath(executable.resolve(strict=False)))
    for process in psutil.process_iter(["exe"]):
        try:
            candidate = process.info.get("exe")
            if candidate is not None and os.path.normcase(candidate) == expected:
                return True
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue
    return False


def restart_outdated_tsf_hosts(*, exclude_pid: int) -> TsfHostRestartResult:
    """Force-stop every outdated TIP host except the requesting WinUI process."""
    if exclude_pid <= 0:
        raise ValueError("exclude_pid must identify the requesting WinUI process")

    latest = find_latest_deployment()
    loaded, inspection_warnings = iter_loaded_dlls(latest)
    targets: list[_RestartTarget] = []
    failed: list[str] = []
    protected_pids = {exclude_pid, os.getpid()}
    seen_target_pids: set[int] = set()

    for item in loaded:
        if (
            item.status != "old"
            or item.pid in protected_pids
            or item.pid in seen_target_pids
        ):
            continue
        seen_target_pids.add(item.pid)
        try:
            process = psutil.Process(item.pid)
            executable = Path(process.exe())
            if not executable.is_file():
                raise OSError(f"executable does not exist: {executable}")
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError) as exc:
            failed.append(f"{item.process_name} (PID {item.pid}): {exc}")
            continue
        targets.append(
            _RestartTarget(
                pid=item.pid,
                process_name=item.process_name,
                executable=executable,
            )
        )

    terminated_targets: list[_RestartTarget] = []
    for target in targets:
        try:
            process = psutil.Process(target.pid)
            process.kill()
            process.wait(timeout=3.0)
            terminated_targets.append(target)
        except psutil.NoSuchProcess:
            terminated_targets.append(target)
        except (psutil.AccessDenied, psutil.TimeoutExpired, OSError) as exc:
            failed.append(f"{target.process_name} (PID {target.pid}): {exc}")

    if terminated_targets:
        time.sleep(0.4)

    relaunched: list[str] = []
    launch_candidates: dict[str, _RestartTarget] = {}
    for target in terminated_targets:
        key = os.path.normcase(os.fspath(target.executable.resolve(strict=False)))
        launch_candidates.setdefault(key, target)
    for target in launch_candidates.values():
        if _is_executable_running(target.executable):
            continue
        try:
            subprocess.Popen(  # noqa: S603
                [os.fspath(target.executable)],
                cwd=os.fspath(target.executable.parent),
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                ),
                close_fds=True,
            )
            relaunched.append(target.process_name)
        except OSError as exc:
            failed.append(f"{target.process_name}: 无法重新启动：{exc}")

    return {
        "terminated": _unique_names(
            [target.process_name for target in terminated_targets]
        ),
        "relaunched": _unique_names(relaunched),
        "failed": failed,
        "warnings": inspection_warnings,
    }


def inspect_tsf_dll_versions(
    *, exclude_pid: int | None = None
) -> TsfDllInspectionResult:
    latest = find_latest_deployment()
    loaded, warnings = iter_loaded_dlls(latest)
    hosts: list[_TsfHostResult] = []
    seen_hosts: set[tuple[str, str]] = set()
    for item in loaded:
        key = item.process_name.casefold(), item.status
        if key in seen_hosts:
            continue
        seen_hosts.add(key)
        hosts.append({"process_name": item.process_name, "status": item.status})
    return {
        "latest": {
            "version": latest.version,
        },
        "hosts": hosts,
        "warnings": warnings,
        "latest_count": sum(item["status"] == "latest" for item in hosts),
        "old_count": sum(item["status"] == "old" for item in hosts),
        "restartable_old_count": len(
            {
                item.process_name.casefold()
                for item in loaded
                if item.status == "old" and item.pid != exclude_pid
            }
        ),
        "unknown_count": sum(item["status"] == "unknown" for item in hosts),
    }
