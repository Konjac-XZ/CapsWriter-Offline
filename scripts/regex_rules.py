"""Manage CapsWriter's regex replacement rules without starting CapsWriter."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.pipeline.regex_replace import (  # noqa: E402
    RegexRule,
    RegexRulesConflictError,
    RegexStage,
    get_regex_rules,
    mutate_regex_rules,
)


def _revision(stage: RegexStage, rules: list[RegexRule]) -> str:
    payload = json.dumps([stage, rules], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _add_rule_options(parser: argparse.ArgumentParser, *, create: bool) -> None:
    parser.add_argument("--pattern", required=create, help="Python regular expression")
    parser.add_argument(
        "--replacement", default="" if create else None, help="Replacement template"
    )
    parser.add_argument(
        "--enabled",
        action=argparse.BooleanOptionalAction,
        default=True if create else None,
    )
    parser.add_argument(
        "--ignore-case",
        action=argparse.BooleanOptionalAction,
        default=True if create else None,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("list", "show rules in execution order and their current revision"),
        ("add", "append a rule"),
        ("update", "change fields in an existing rule"),
        ("delete", "remove a rule"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("stage", choices=("asr", "polish"))
        if name in ("update", "delete"):
            command.add_argument("index", type=int, help="1-based position from list")
            command.add_argument("--revision", required=True, help="Revision from list")
        if name in ("add", "update"):
            _add_rule_options(command, create=name == "add")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    stage: RegexStage = args.stage

    def change(rules: list[RegexRule]) -> list[RegexRule]:
        if args.command == "add":
            rules.append(
                RegexRule(
                    pattern=args.pattern,
                    replacement=args.replacement,
                    enabled=args.enabled,
                    ignore_case=args.ignore_case,
                )
            )
            return rules

        if args.revision != _revision(stage, rules):
            raise RegexRulesConflictError("规则已变更，请重新运行 list 获取序号和版本")
        if not 1 <= args.index <= len(rules):
            raise ValueError(f"规则序号超出范围：{args.index}")
        index = args.index - 1
        if args.command == "delete":
            rules.pop(index)
            return rules

        old = rules[index]
        if all(
            value is None
            for value in (
                args.pattern,
                args.replacement,
                args.enabled,
                args.ignore_case,
            )
        ):
            raise ValueError("请指定至少一个要更新的字段")
        rules[index] = RegexRule(
            pattern=old["pattern"] if args.pattern is None else args.pattern,
            replacement=(
                old["replacement"] if args.replacement is None else args.replacement
            ),
            enabled=old["enabled"] if args.enabled is None else args.enabled,
            ignore_case=(
                old["ignore_case"] if args.ignore_case is None else args.ignore_case
            ),
        )
        return rules

    try:
        snapshot = (
            get_regex_rules()
            if args.command == "list"
            else mutate_regex_rules(stage, change)
        )
    except RegexRulesConflictError as exc:
        print(exc, file=sys.stderr)
        return 3
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(exc, file=sys.stderr)
        return 1

    rules = snapshot[stage]
    print(
        json.dumps(
            {"stage": stage, "revision": _revision(stage, rules), "rules": rules},
            ensure_ascii=True,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
