"""On-demand adapter for the existing TSF loaded-DLL inspection tooling."""

from __future__ import annotations

from typing import TypedDict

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
    unknown_count: int


def inspect_tsf_dll_versions() -> TsfDllInspectionResult:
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
        "unknown_count": sum(item["status"] == "unknown" for item in hosts),
    }
