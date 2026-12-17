"""Match local control rules in configuration order."""

from collections.abc import Mapping
from typing import cast

from src.polish.active_textbox_state import ActiveTextBoxState

_CONTEXT_RULE_FIELDS = frozenset(
    {
        "source",
        "process_id",
        "process_name",
        "window_title",
        "window_class_name",
        "control_name",
        "control_class_name",
        "control_type",
        "automation_id",
        "is_enabled",
        "is_keyboard_focusable",
        "has_keyboard_focus",
        "is_password",
    }
)


def _match_context_rules(
    rules: object,
    state: ActiveTextBoxState | None,
) -> list[str]:
    instructions: list[str] = []
    for rule in _matching_context_rules(rules, state):
        instruction = rule.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            continue
        instructions.append(instruction.strip())
    return instructions


def _should_strip_trailing_sentence_punctuation(
    rules: object,
    state: ActiveTextBoxState | None,
) -> bool:
    return any(
        rule.get("strip_trailing_sentence_punctuation") is True
        for rule in _matching_context_rules(rules, state)
    )


def _matching_context_rules(
    rules: object,
    state: ActiveTextBoxState | None,
) -> list[Mapping[str, object]]:
    if state is None or not isinstance(rules, list):
        return []

    matched: list[Mapping[str, object]] = []
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        typed_rule = cast(Mapping[str, object], rule)
        conditions = typed_rule.get("match")
        alternatives = conditions if isinstance(conditions, list) else [conditions]
        if any(
            _context_rule_condition_matches(condition, state)
            for condition in alternatives
        ):
            matched.append(typed_rule)
    return matched


def _context_rule_condition_matches(
    condition: object,
    state: ActiveTextBoxState,
) -> bool:
    if not isinstance(condition, Mapping) or not condition:
        return False
    typed_condition = cast(Mapping[str, object], condition)
    return all(
        field in _CONTEXT_RULE_FIELDS
        and _context_rule_values_equal(getattr(state, field), expected)
        for field, expected in typed_condition.items()
    )


def _context_rule_values_equal(actual: object, expected: object) -> bool:
    if actual is None or expected is None:
        return False
    if isinstance(actual, str) and isinstance(expected, str):
        return actual.strip().casefold() == expected.strip().casefold()
    return actual == expected
