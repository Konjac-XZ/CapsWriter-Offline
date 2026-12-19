from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Sequence


CLSID = "{B635F2D7-83A5-462D-A3CE-DA8284B49D93}"
PROFILE_GUID = "{68CE1F8D-F760-4D4D-A738-BC80C01E6726}"
DLL_NAME = "CapsWriterSpeechTip.dll"
PROJECT_DIR = Path(__file__).resolve().parent
REGISTRY_KEY = rf"Software\Classes\CLSID\{CLSID}\InprocServer32"
CLASS_KEY = REGISTRY_KEY.rsplit("\\", 1)[0]
PROFILE_KEY = (
    rf"Software\Microsoft\CTF\TIP\{CLSID}"
    rf"\LanguageProfile\0x00000804\{PROFILE_GUID}"
)


class WorkflowError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Architecture:
    name: str
    registry_view: int
    regsvr32: Path
    build_preset: str
    build_dir: str
    build_dll: Path


@dataclass(frozen=True, slots=True)
class RegistrationState:
    architecture: Architecture
    registered_path: Path | None
    machine_path: Path | None = None
    user_path: Path | None = None


def architectures() -> tuple[Architecture, Architecture]:
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    return (
        Architecture(
            name="x64",
            registry_view=0x0100,
            regsvr32=system_root / "System32" / "regsvr32.exe",
            build_preset="x64-release",
            build_dir="build-x64",
            build_dll=PROJECT_DIR / "build-x64" / "Release" / DLL_NAME,
        ),
        Architecture(
            name="x86",
            registry_view=0x0200,
            regsvr32=system_root / "SysWOW64" / "regsvr32.exe",
            build_preset="x86-release",
            build_dir="build-x86",
            build_dll=PROJECT_DIR / "build-x86" / "Release" / DLL_NAME,
        ),
    )


def normalized_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def command_text(command: Sequence[os.PathLike[str] | str]) -> str:
    return subprocess.list2cmdline([os.fspath(part) for part in command])


def run_command(
    command: Sequence[os.PathLike[str] | str],
    *,
    dry_run: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str] | None:
    print(f"> {command_text(command)}")
    if dry_run:
        return None
    return subprocess.run(
        [os.fspath(part) for part in command],
        cwd=PROJECT_DIR,
        check=check,
        text=True,
    )


def read_com_path(
    architecture: Architecture, hive: int, key_path: str = REGISTRY_KEY
) -> Path | None:
    import winreg

    try:
        with winreg.OpenKey(
            hive,
            key_path,
            0,
            winreg.KEY_READ | architecture.registry_view,
        ) as key:
            value, value_type = winreg.QueryValueEx(key, "")
    except FileNotFoundError:
        return None
    if value_type not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not value:
        raise WorkflowError(
            f"{architecture.name} registration has an invalid default value"
        )
    if value_type == winreg.REG_EXPAND_SZ:
        value = os.path.expandvars(value)
    return Path(value)


def read_registration(architecture: Architecture) -> RegistrationState:
    import winreg

    machine = read_com_path(architecture, winreg.HKEY_LOCAL_MACHINE)
    user = read_com_path(architecture, winreg.HKEY_CURRENT_USER)
    return RegistrationState(architecture, machine or user, machine, user)


def registration_states() -> tuple[RegistrationState, RegistrationState]:
    x64, x86 = architectures()
    return read_registration(x64), read_registration(x86)


def profile_enabled() -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROFILE_KEY) as key:
            value, value_type = winreg.QueryValueEx(key, "Enable")
    except FileNotFoundError:
        return False
    return value_type == winreg.REG_DWORD and value == 1


def parse_tasklist_hosts(output: str) -> list[tuple[int, str]]:
    hosts: list[tuple[int, str]] = []
    for row in csv.reader(output.splitlines()):
        if len(row) < 2 or not row[0].casefold().endswith(".exe"):
            continue
        try:
            pid = int(row[1])
        except ValueError:
            continue
        hosts.append((pid, row[0]))
    return hosts


def loaded_host_candidates() -> list[tuple[int, str]]:
    try:
        result = subprocess.run(
            ["tasklist.exe", "/m", DLL_NAME, "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkflowError(f"cannot enumerate TSF hosts: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise WorkflowError(f"tasklist failed ({result.returncode}): {detail}")
    return parse_tasklist_hosts(result.stdout)


def loaded_hosts() -> list[str]:
    return [f"{name}, {pid}" for pid, name in loaded_host_candidates()]


def print_status() -> None:
    print("TSF Speech TIP registration status:")
    for state in registration_states():
        if state.registered_path is None:
            status = "not registered"
        else:
            suffix = "" if state.registered_path.exists() else " [DLL missing]"
            scope = "HKLM" if state.machine_path else "HKCU (legacy)"
            status = f"{scope}: {state.registered_path}{suffix}"
        print(f"  {state.architecture.name}: {status}")
        if state.machine_path and state.user_path:
            print(f"    WARNING: HKCU override: {state.user_path}")
    print(
        f"  TSF language profile: {'enabled' if profile_enabled() else 'not enabled'}"
    )
    hosts = loaded_hosts()
    if hosts:
        print("Loaded by:")
        for host in hosts:
            print(f"  {host}")
    else:
        print("Loaded by: no running process")


def require_supported_host() -> None:
    if platform.system() != "Windows":
        raise WorkflowError("TSF registration is supported only on Windows")


def require_elevated() -> None:
    if not bool(ctypes.windll.shell32.IsUserAnAdmin()):
        raise WorkflowError(
            "Administrator privileges are required before changing TSF categories. "
            "Run this command through sudo or an elevated terminal."
        )
    if sys.maxsize <= 2**32:
        raise WorkflowError("Use 64-bit Python to manage both registry views")


def check_previous_dlls(
    states: Sequence[RegistrationState], *, uninstalling: bool
) -> None:
    for state in states:
        registered = state.registered_path
        if registered is not None and not registered.is_file():
            message = f"{state.architecture.name} registered DLL missing: {registered}"
            if uninstalling:
                raise WorkflowError(f"{message}. Run install to repair it first.")
            print(f"WARNING: {message}. Reinstalling with a registry backup.")


def report_loaded_hosts() -> None:
    try:
        hosts = loaded_hosts()
    except WorkflowError as exc:
        print(f"WARNING: {exc}")
        return
    if not hosts:
        return
    print(
        "INFO: these processes keep using their already-loaded DLL until they "
        "restart; registration will point new processes at the new version:"
    )
    for host in hosts:
        print(f"  {host}")


def build_and_test_commands() -> list[list[str]]:
    commands: list[list[str]] = []
    for architecture in architectures():
        configure = "vs2022-x64" if architecture.name == "x64" else "vs2022-x86"
        commands.extend(
            [
                ["cmake", "--preset", configure],
                ["cmake", "--build", "--preset", architecture.build_preset],
                [
                    "ctest",
                    "--test-dir",
                    architecture.build_dir,
                    "-C",
                    "Release",
                    "--output-on-failure",
                ],
            ]
        )
    return commands


def deployment_id() -> str:
    digest = hashlib.sha256()
    for architecture in architectures():
        if not architecture.build_dll.exists():
            raise WorkflowError(
                f"{architecture.name} Release DLL not found: {architecture.build_dll}"
            )
        digest.update(architecture.name.encode("ascii"))
        digest.update(architecture.build_dll.read_bytes())
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{timestamp}-{digest.hexdigest()[:12]}-{os.getpid()}"


def versions_root() -> Path:
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE,
        r"SOFTWARE\Microsoft\Windows\CurrentVersion",
        0,
        winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
    ) as key:
        program_files = Path(winreg.QueryValueEx(key, "ProgramFilesDir")[0])
    return program_files / "CapsWriter-Offline" / "TSF" / "versions"


def deployment_paths(version: str) -> dict[str, Path]:
    root = versions_root() / version
    return {
        architecture.name: root / architecture.name / DLL_NAME
        for architecture in architectures()
    }


def regsvr32_command(
    architecture: Architecture, dll: Path, *, unregister: bool = False
) -> list[os.PathLike[str] | str]:
    command: list[os.PathLike[str] | str] = [architecture.regsvr32, "/s"]
    if unregister:
        command.append("/u")
    command.append(dll)
    return command


def probe_command(arch: Architecture, expected: Path) -> list[Path | str]:
    return [arch.build_dll.with_name("VerifyTipRegistration.exe"), CLSID, expected]


def verify_registered(expected_paths: dict[str, Path]) -> None:
    import winreg

    errors: list[str] = []
    for state in registration_states():
        expected = expected_paths[state.architecture.name]
        merged = read_com_path(
            state.architecture,
            winreg.HKEY_CLASSES_ROOT,
            rf"CLSID\{CLSID}\InprocServer32",
        )
        if state.user_path is not None:
            errors.append(f"{state.architecture.name}: legacy HKCU override remains")
        for scope, path in (("HKLM", state.machine_path), ("HKCR", merged)):
            if path is None or normalized_path(path) != normalized_path(expected):
                errors.append(
                    f"{state.architecture.name} {scope} points to {path}, expected {expected}"
                )
    if not profile_enabled():
        errors.append("the zh-CN TSF language profile is not enabled")
    if errors:
        raise WorkflowError(
            "Registration verification failed:\n  " + "\n  ".join(errors)
        )

    for arch in architectures():
        command = probe_command(arch, expected_paths[arch.name])
        print(f"> {command_text(command)}", flush=True)
        try:
            subprocess.run(command, check=True, timeout=15, cwd=PROJECT_DIR)
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkflowError(
                f"{arch.name} COM creation check failed: {exc}"
            ) from exc


def verify_current() -> None:
    expected = {}
    for state in registration_states():
        path = state.machine_path
        if path is None or not path.is_file():
            raise WorkflowError(
                f"{state.architecture.name} machine DLL missing: {path}"
            )
        expected[state.architecture.name] = path
    if expected["x64"].parent.parent != expected["x86"].parent.parent:
        raise WorkflowError("x64 and x86 point to different deployments")
    verify_registered(expected)
    print("x64 and x86 registration and COM creation verified.")


def verify_unregistered() -> None:
    remaining = [
        state.architecture.name
        for state in registration_states()
        if state.registered_path is not None
    ]
    if remaining:
        raise WorkflowError(
            "Unregistration verification failed for: " + ", ".join(remaining)
        )
    if profile_enabled():
        raise WorkflowError("Unregistration left the TSF language profile enabled")


def check_directory(path: Path) -> None:
    attrs = path.lstat().st_file_attributes
    if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT or not path.is_dir():
        raise WorkflowError(f"Unsafe deployment directory: {path}")


def prepare_deployment(root: Path) -> None:
    versions = versions_root()
    if (
        root.parent != versions
        or not root.name.strip("-")
        or any(c not in "0123456789abcdef-" for c in root.name)
    ):
        raise WorkflowError(f"Invalid deployment path: {root}")
    check_directory(versions.parents[2])
    for parent in (versions.parents[1], versions.parent, versions):
        parent.mkdir(exist_ok=True)
        check_directory(parent)
    check_permissions(versions)
    root.mkdir(exist_ok=False)
    check_directory(root)


def check_permissions(path: Path) -> None:
    run_command(
        [
            Path(os.environ["SystemRoot"])
            / "System32/WindowsPowerShell/v1.0/powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            PROJECT_DIR / "check_deployment_acl.ps1",
            path,
            versions_root().parents[1],
        ]
    )


def backup_registration(directory: Path) -> list[tuple[Path, str]]:
    """Save both COM views and TSF metadata without executing any legacy DLL."""
    import winreg

    directory.mkdir(exist_ok=False)
    backups = []
    for architecture in architectures():
        view = "/reg:64" if architecture.name == "x64" else "/reg:32"
        for label, hive in (
            ("HKCU", winreg.HKEY_CURRENT_USER),
            ("HKLM", winreg.HKEY_LOCAL_MACHINE),
        ):
            for kind, key in (
                ("com", CLASS_KEY),
                ("tip", rf"Software\Microsoft\CTF\TIP\{CLSID}"),
            ):
                try:
                    with winreg.OpenKey(
                        hive, key, 0, winreg.KEY_READ | architecture.registry_view
                    ):
                        pass
                except FileNotFoundError:
                    continue
                dest = directory / f"{architecture.name}-{label}-{kind}.reg"
                run_command(["reg.exe", "export", f"{label}\\{key}", dest, view])
                backups.append((dest, view))
    return backups


def remove_user_override(architecture: Architecture) -> None:
    import winreg

    # Only remove the two keys created by the legacy DLL, never a subtree.
    for path in (REGISTRY_KEY, CLASS_KEY):
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                path,
                0,
                winreg.KEY_READ | architecture.registry_view,
            ) as key:
                children, values, _ = winreg.QueryInfoKey(key)
                names = {winreg.EnumValue(key, i)[0].lower() for i in range(values)}
                allowed = {"", "threadingmodel"} if path == REGISTRY_KEY else set()
                if children or names - allowed:
                    raise WorkflowError(f"Unexpected legacy COM data at {path}")
            winreg.DeleteKeyEx(
                winreg.HKEY_CURRENT_USER, path, architecture.registry_view
            )
        except FileNotFoundError:
            continue


def register_deployment(deployed: dict[str, Path]) -> None:
    previous = registration_states()
    enabled = profile_enabled()
    backups = backup_registration(deployed["x64"].parents[1] / "registry-before")
    attempted: list[Architecture] = []
    try:
        for arch in architectures():
            attempted.append(arch)
            run_command(regsvr32_command(arch, deployed[arch.name]))
        # Old binaries from a stale --skip-build must not erase the old registration.
        for state in registration_states():
            if state.machine_path != deployed[state.architecture.name]:
                raise WorkflowError(
                    "Machine COM registration missing. Rebuild the native DLLs."
                )
        for arch in architectures():
            remove_user_override(arch)
        verify_registered(deployed)
    except BaseException:
        print("Restoring the previous registration...")
        for arch in reversed(attempted):
            run_command(
                regsvr32_command(arch, deployed[arch.name], unregister=True),
                check=False,
            )
        failures = []
        for path, view in backups:
            result = run_command(["reg.exe", "import", path, view], check=False)
            if result and result.returncode:
                failures.append(str(path))
        if (
            failures
            or registration_states() != previous
            or profile_enabled() != enabled
        ):
            raise WorkflowError(
                f"Rollback incomplete. Check registry-before: {failures}"
            )
        raise


def stage_release() -> dict[str, Path]:
    """Stage both architectures without modifying the current registration."""
    version = deployment_id()
    for arch in architectures():
        if not arch.build_dll.with_name("VerifyTipRegistration.exe").is_file():
            raise WorkflowError(
                f"Missing {arch.name} COM verifier. Rebuild without --skip-build."
            )
    deployed = deployment_paths(version)
    prepare_deployment(deployed["x64"].parents[1])
    for arch in architectures():
        destination = deployed[arch.name]
        destination.parent.mkdir(exist_ok=False)
        shutil.copyfile(arch.build_dll, destination)
        check_permissions(destination)
    return deployed


def install(*, skip_build: bool, dry_run: bool, require_empty: bool = False) -> None:
    if not dry_run:
        require_elevated()
    previous = registration_states()
    if require_empty and any(state.registered_path for state in previous):
        raise WorkflowError(
            "Existing TSF registration. Inspect status before restoring."
        )
    check_previous_dlls(previous, uninstalling=False)
    report_loaded_hosts()

    build_commands: list[Sequence[os.PathLike[str] | str]] = []
    if not skip_build:
        build_commands.extend(build_and_test_commands())
    command_processor = os.environ.get("ComSpec", "cmd.exe")

    if dry_run:
        for command in build_commands:
            run_command(command, dry_run=True)
        preview_paths = deployment_paths("<version-id>")
        print("> copy x64 and x86 Release DLLs into a new version directory")
        run_command(
            [
                command_processor,
                "/d",
                "/c",
                PROJECT_DIR / "signing" / "sign.cmd",
                preview_paths["x64"],
                preview_paths["x86"],
            ],
            dry_run=True,
        )
        for architecture in architectures():
            run_command(
                regsvr32_command(architecture, preview_paths[architecture.name]),
                dry_run=True,
            )
        print(
            "> remove old HKCU overrides, verify x64/x86 HKLM and HKCR COM paths and the TSF language profile"
        )
        for arch in architectures():
            run_command(probe_command(arch, preview_paths[arch.name]), dry_run=True)
        return

    for command in build_commands:
        run_command(command)

    deployed = stage_release()
    deployment_root = next(iter(deployed.values())).parents[1]

    run_command(
        [
            command_processor,
            "/d",
            "/c",
            PROJECT_DIR / "signing" / "sign.cmd",
            deployed["x64"],
            deployed["x86"],
        ]
    )
    register_deployment(deployed)

    print("x64 and x86 TSF DLLs signed, registered, and verified through COM.")
    print(f"Versioned deployment: {deployment_root}")
    print("Already-running applications keep the old DLL until they restart.")


def uninstall(*, dry_run: bool) -> None:
    if not dry_run:
        require_elevated()
    states = registration_states()
    check_previous_dlls(states, uninstalling=True)
    report_loaded_hosts()
    for state in states:
        path = state.machine_path
        if state.user_path or (
            path
            and (
                path.parent.parent.parent != versions_root()
                or path.parent.name != state.architecture.name
                or path.name != DLL_NAME
            )
        ):
            raise WorkflowError(
                "Run install first to migrate legacy registrations safely"
            )
        if path and not dry_run:
            check_permissions(path)
    for state in reversed(states):
        if state.registered_path is None:
            print(f"{state.architecture.name}: already unregistered")
            continue
        assert state.registered_path is not None
        run_command(
            regsvr32_command(
                state.architecture,
                state.registered_path,
                unregister=True,
            ),
            dry_run=dry_run,
        )
    if not dry_run:
        verify_unregistered()
        print("x64 and x86 TSF registrations were removed and verified.")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build, test, sign, register, verify, or unregister the TSF TIP."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    install_parser = subparsers.add_parser(
        "install",
        help="build, test, sign, deploy side by side, register, and verify both DLLs",
    )
    install_parser.add_argument(
        "--skip-build",
        action="store_true",
        help="reuse the existing x64/x86 Release build outputs",
    )
    install_parser.add_argument(
        "--dry-run", action="store_true", help="show the planned commands only"
    )
    uninstall_parser = subparsers.add_parser(
        "uninstall", help="unregister both DLLs without deleting deployed versions"
    )
    uninstall_parser.add_argument("--dry-run", action="store_true")
    subparsers.add_parser("status", help="show both registry views and loaded hosts")
    subparsers.add_parser(
        "verify", help="check registration and create both COM services"
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        require_supported_host()
        args = parse_args(sys.argv[1:] if argv is None else argv)
        if args.command == "status":
            print_status()
        elif args.command == "verify":
            verify_current()
        elif args.command == "install":
            install(skip_build=args.skip_build, dry_run=args.dry_run)
        elif args.command == "uninstall":
            uninstall(dry_run=args.dry_run)
        return 0
    except (WorkflowError, OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
