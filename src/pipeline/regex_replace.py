"""Store and apply the regular expression rules in config/regex.yaml."""

import logging
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, TypedDict, cast

import yaml

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _config_dir = Path(sys.executable).parent / "config"
else:
    _config_dir = Path(__file__).parent.parent.parent / "config"

_regex_yaml_path = _config_dir / "regex.yaml"
_LOGGER = logging.getLogger("capswriter.pipeline.regex_replace")
_write_lock = threading.Lock()

RegexStage = Literal["asr", "polish"]
_STAGES: tuple[RegexStage, ...] = ("asr", "polish")
_CompiledRules = tuple[tuple[re.Pattern[str], str], ...]
_FileSignature = tuple[int, int, int, int]
_RULE_ERRORS = (ValueError, re.error, IndexError, OverflowError, RecursionError)


class RegexRule(TypedDict):
    pattern: str
    replacement: str
    enabled: bool
    ignore_case: bool


class RegexRulesConflictError(ValueError):
    """The selected stage changed since the writer loaded it."""


@contextmanager
def _process_write_lock() -> Iterator[None]:
    # Use a stable sidecar, since atomic writes replace the YAML file's inode.
    lock_path = _regex_yaml_path.with_suffix(".yaml.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _read_document() -> tuple[str | None, dict[str, object]]:
    try:
        source = _regex_yaml_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, {}
    document = yaml.safe_load(source)
    if document is None:
        return source, {}
    if not isinstance(document, dict):
        raise ValueError("正则规则文件必须包含 YAML 映射")
    return source, document


def _parse_rule(raw: object) -> RegexRule:
    if not isinstance(raw, dict):
        raise ValueError("规则必须是对象")
    raw = cast(dict[str, object], raw)
    pattern = raw.get("pattern")
    replacement = raw.get("replacement", "")
    enabled = raw.get("enabled", True)
    ignore_case = raw.get("ignore_case", True)
    if not isinstance(pattern, str):
        raise ValueError("正则表达式必须是字符串")
    if not isinstance(replacement, str):
        raise ValueError("替换内容必须是字符串")
    if not isinstance(enabled, bool) or not isinstance(ignore_case, bool):
        raise ValueError("启用和忽略大小写必须是布尔值")
    return RegexRule(
        pattern=pattern,
        replacement=replacement,
        enabled=enabled,
        ignore_case=ignore_case,
    )


def _raw_stage_rules(document: dict[str, object], stage: RegexStage) -> object:
    # The original file stored a single list under "rules".
    legacy_rules = document.get("rules", []) if stage == "asr" else []
    return document.get(stage, legacy_rules)


def _parse_stage_rules(raw_rules: object) -> list[RegexRule]:
    if not isinstance(raw_rules, list):
        raise ValueError("正则替换规则必须是列表")
    rules = []
    for index, raw_rule in enumerate(raw_rules, 1):
        try:
            rules.append(_parse_rule(raw_rule))
        except ValueError as exc:
            raise ValueError(f"第 {index} 条规则无效：{exc}") from exc
    return rules


def _get_snapshot(document: dict[str, object]) -> dict[RegexStage, list[RegexRule]]:
    snapshot: dict[RegexStage, list[RegexRule]] = {"asr": [], "polish": []}
    for stage in _STAGES:
        try:
            snapshot[stage] = _parse_stage_rules(_raw_stage_rules(document, stage))
        except ValueError as exc:
            raise ValueError(f"无法读取正则替换 {stage} 规则：{exc}") from exc
    return snapshot


def _compile_rule(rule: RegexRule) -> tuple[re.Pattern[str], str]:
    if not rule["pattern"]:
        raise ValueError("正则表达式不能为空")
    pattern = re.compile(
        rule["pattern"], flags=re.IGNORECASE if rule["ignore_case"] else 0
    )
    replacement = rule["replacement"]
    # Python validates the replacement template even when the input does not match.
    pattern.sub(replacement, "")
    return pattern, replacement


def _validate_rules(
    rules: list[RegexRule], *, validate_disabled: bool = False
) -> _CompiledRules:
    compiled: list[tuple[re.Pattern[str], str]] = []
    for index, rule in enumerate(rules, 1):
        if not rule["enabled"] and not validate_disabled:
            continue
        try:
            compiled_rule = _compile_rule(rule)
        except _RULE_ERRORS as exc:
            raise ValueError(f"第 {index} 条规则无效：{exc}") from exc
        if rule["enabled"]:
            compiled.append(compiled_rule)
    return tuple(compiled)


_compiled_rules: dict[RegexStage, _CompiledRules] = {"asr": (), "polish": ()}
_cached_signature: _FileSignature | None = None


def _file_signature() -> _FileSignature | None:
    try:
        stat = _regex_yaml_path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _refresh_compiled_rules() -> None:
    global _cached_signature
    try:
        if _file_signature() == _cached_signature:
            return
        with _write_lock:
            signature = _file_signature()
            if signature == _cached_signature:
                return
            try:
                _, document = _read_document()
            except (ValueError, yaml.YAMLError) as exc:
                if _file_signature() == signature:
                    _cached_signature = signature
                    _LOGGER.warning("无法重载正则替换规则：%s", exc)
                return
            if _file_signature() != signature:
                return
            for stage in _STAGES:
                try:
                    rules = _parse_stage_rules(_raw_stage_rules(document, stage))
                    _compiled_rules[stage] = _validate_rules(rules)
                except ValueError as exc:
                    _LOGGER.warning("无法重载正则替换 %s 规则：%s", stage, exc)
            _cached_signature = signature
    except OSError as exc:
        # Keep the previous rules and retry on the next application.
        _LOGGER.debug("暂时无法读取正则替换规则：%s", exc)


def get_regex_rules() -> dict[RegexStage, list[RegexRule]]:
    with _write_lock:
        _, document = _read_document()
        return _get_snapshot(document)


def set_regex_rules(
    stage: object, rules: object, *, expected_rules: object = None
) -> dict[RegexStage, list[RegexRule]]:
    replacement = _parse_stage_rules(rules)
    expected = None if expected_rules is None else _parse_stage_rules(expected_rules)

    def replace(current: list[RegexRule]) -> list[RegexRule]:
        if expected is not None and current != expected and current != replacement:
            raise RegexRulesConflictError(
                "这组正则替换规则已被其他进程修改，请重新加载"
            )
        return replacement

    return mutate_regex_rules(stage, replace)


def mutate_regex_rules(
    stage: object, transform: Callable[[list[RegexRule]], list[RegexRule]]
) -> dict[RegexStage, list[RegexRule]]:
    """Edit one stage under the same transaction lock used by all writers."""
    if not isinstance(stage, str) or (stage != "asr" and stage != "polish"):
        raise ValueError("无效的正则替换阶段")
    stage = cast(RegexStage, stage)
    with _write_lock, _process_write_lock():
        original, document = _read_document()
        snapshot = _get_snapshot(document)
        current = snapshot[stage]
        updated = _parse_stage_rules(transform([rule.copy() for rule in current]))
        _validate_rules(updated, validate_disabled=True)
        if updated == current and stage in document:
            return snapshot
        document[stage] = updated
        if stage == "asr":
            document.pop("rules", None)
        _write_document(original, document)
        snapshot[stage] = updated
        return snapshot


def _write_document(original: str | None, document: dict[str, object]) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=_regex_yaml_path.parent,
            prefix=f".{_regex_yaml_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary = Path(file.name)
            yaml.safe_dump(document, file, allow_unicode=True, sort_keys=False)
            file.flush()
            os.fsync(file.fileno())
        _replace_document(temporary, original)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _replace_document(temporary: Path, original: str | None) -> None:
    for attempt in range(3):
        try:
            current = _regex_yaml_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            current = None
        if current != original:
            raise RegexRulesConflictError("正则规则文件在保存期间发生变化，请重新加载")
        try:
            os.replace(temporary, _regex_yaml_path)
            return
        except OSError as exc:
            # A reader on Windows can briefly deny the atomic rename.
            if getattr(exc, "winerror", None) not in {32, 33} or attempt == 2:
                raise
            time.sleep(0.025)


def apply_regex_replacements(text: str, stage: RegexStage = "asr") -> str:
    """Apply the selected stage's enabled rules in their configured order."""
    _refresh_compiled_rules()
    for pattern, replacement in _compiled_rules[stage]:
        text = pattern.sub(replacement, text)
    return text
