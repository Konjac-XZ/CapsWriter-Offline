"""Guard direct imports, including function-local and type-only imports."""

import ast
import os
import subprocess
import sys
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Domain modules may consume contracts without loading concrete implementations.
_DOMAIN_BLOCKED = (
    "src.gui_api",
    "src.tsf_ipc",
    "src.polish.providers",
    "src.provider.provider_config",
    "src.transcribe.providers",
    *(
        f"src.transcribe.{folder.name}"
        for folder in (ROOT / "src/transcribe").iterdir()
        if folder.is_dir() and not folder.name.startswith("_")
    ),
)

# The state and textbox modules also export data types used by the pure helpers.
_PURE_BLOCKED = (
    "config",
    "src.infra.config",
    "core_client",
    "src.infra.cosmic",
    "src.gui_api",
    "src.tsf_ipc",
    "src.polish.active_textbox_state.get_active_textbox_state",
    "src.polish.textbox_context.get_active_textbox_context",
    "src.polish.config_cache",
    "src.polish.context_providers",
    "src.polish.request_context",
    "src.polish.llm_polish",
    "src.polish.foreground",
    "src.polish.providers",
    "src.polish.polish_service",
    "src.polish.translation_service",
    "litellm",
    "httpx",
    "requests",
    "aiohttp",
    "urllib.request",
)

_BLOCKED = {
    "src.pipeline.dictation": _DOMAIN_BLOCKED,
    "src.provider.domain": _DOMAIN_BLOCKED,
    "src.polish.history": ("src.polish.llm_polish",),
    "src.polish.prompt_builder": _PURE_BLOCKED,
    "src.polish.context_rules": _PURE_BLOCKED,
    "src.polish.textbox_formatting": _PURE_BLOCKED,
    "src.audio.events": ("src.pipeline", "src.audio.send_audio"),
}


def _imports(tree: ast.Module, package: str) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}"


def test_direct_import_boundaries() -> None:
    violations = []
    checked = set()
    for path in (*ROOT.glob("*.py"), *(ROOT / "src").rglob("*.py")):
        relative = path.relative_to(ROOT)
        module = ".".join(relative.with_suffix("").parts)
        checked.add(module)
        blocked = ("tests", *_BLOCKED.get(module, ()))
        if module != "src.pipeline.recv_result":
            blocked += ("src.infra.cosmic",)
        tree = ast.parse(path.read_bytes(), filename=str(relative))
        for line, target in _imports(tree, module.rpartition(".")[0]):
            if any(target == name or target.startswith(name + ".") for name in blocked):
                violations.append(f"{relative}:{line} imports {target}")
    assert not _BLOCKED.keys() - checked, "Update architecture rules for moved modules"
    assert not violations, "\n".join(sorted(violations))


def test_relative_and_local_imports_cannot_bypass_boundaries() -> None:
    tree = ast.parse(
        "def build():\n"
        "    from . import llm_polish as polish\n"
        "    from ..gui_api import service\n"
        "    import tests.support.polish as doubles\n"
    )
    assert list(_imports(tree, "src.polish")) == [
        (2, "src.polish.llm_polish"),
        (3, "src.gui_api.service"),
        (4, "tests.support.polish"),
    ]


@pytest.mark.parametrize(
    "module",
    ["src.polish.model_profiles", "src.polish.providers", "src.polish.prompt_builder"],
)
def test_polish_import_in_fresh_interpreter(module: str) -> None:
    # pytest collection populates sys.modules, masking import-order cycles.
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=ROOT,
        env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
