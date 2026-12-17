from __future__ import annotations

import asyncio
from typing import Any, cast

from src.gui_api.protocol import Payload
from src.personalization.reflection import request_manual_reflection
from src.personalization.store import (
    RuleConflictEdit,
    clear_personalization_data,
    create_learned_rule,
    delete_learned_rule,
    discard_pending_corrections,
    get_learned_rules_snapshot,
    get_pending_rule_conflicts,
    resolve_rule_conflict,
    save_rule_conflict_edits,
    set_learned_rule_enabled,
    set_learned_rule_reviewed,
    update_learned_rule,
)
from src.pipeline.channels import DictationChannels


def _parse_rule_conflict_edit(value: object) -> RuleConflictEdit:
    if not isinstance(value, dict):
        raise ValueError("conflict rule must be an object")
    value = cast(dict[str, object], value)
    rule_id = value.get("id")
    updated_at = value.get("updated_at")
    preferred = value.get("preferred_value")
    avoid = value.get("avoid_values")
    keywords = value.get("keywords")
    if (
        type(rule_id) is not int
        or rule_id <= 0
        or not isinstance(updated_at, (int, float))
        or isinstance(updated_at, bool)
        or not isinstance(preferred, str)
        or not isinstance(avoid, list)
        or not isinstance(keywords, list)
        or any(not isinstance(item, str) for item in (*avoid, *keywords))
    ):
        raise ValueError("invalid conflict rule fields")
    return RuleConflictEdit(
        id=rule_id,
        updated_at=float(updated_at),
        preferred_value=preferred,
        avoid_values=tuple(cast(list[str], avoid)),
        keywords=tuple(cast(list[str], keywords)),
    )


def _rule_lists(payload: Payload) -> tuple[list[Any], list[Any]]:
    avoid_values = payload.get("avoid_values", [])
    keywords = payload.get("keywords", [])
    if not isinstance(avoid_values, list) or not isinstance(keywords, list):
        raise ValueError("avoid_values and keywords must be arrays")
    return avoid_values, keywords


async def handle_get_learned_rules(
    _channels: DictationChannels, payload: Payload
) -> object:
    return await asyncio.to_thread(
        get_learned_rules_snapshot,
        limit=int(payload.get("limit", 500)),
        offset=int(payload.get("offset", 0)),
        status=str(payload.get("status", "all")),
        review=str(payload.get("review", "all")),
        sort=str(payload.get("sort", "usage_desc")),
        query=str(payload.get("query", "")),
    )


async def handle_start_personalization_learning(
    _channels: DictationChannels, _payload: Payload
) -> object:
    return request_manual_reflection()


async def handle_discard_pending_corrections(
    _channels: DictationChannels, _payload: Payload
) -> object:
    return await asyncio.to_thread(discard_pending_corrections)


async def handle_get_rule_conflicts(
    _channels: DictationChannels, _payload: Payload
) -> object:
    return {"items": await asyncio.to_thread(get_pending_rule_conflicts)}


async def handle_save_rule_conflict_edits(
    _channels: DictationChannels, payload: Payload
) -> object:
    rule_id = payload.get("rule_id")
    old_rules = payload.get("old_rules")
    if type(rule_id) is not int or not isinstance(old_rules, list):
        raise ValueError("invalid conflict edit request")
    new_rule = _parse_rule_conflict_edit(payload.get("new_rule"))
    edits = [_parse_rule_conflict_edit(value) for value in old_rules]
    await asyncio.to_thread(save_rule_conflict_edits, rule_id, new_rule, edits)
    return {"saved": rule_id}


async def handle_resolve_rule_conflict(
    _channels: DictationChannels, payload: Payload
) -> object:
    rule_id = int(payload.get("rule_id", 0))
    await asyncio.to_thread(
        resolve_rule_conflict, rule_id, str(payload.get("action", ""))
    )
    return {"resolved": rule_id}


async def handle_create_learned_rule(
    _channels: DictationChannels, payload: Payload
) -> object:
    avoid_values, keywords = _rule_lists(payload)
    rule_id = await asyncio.to_thread(
        create_learned_rule,
        preferred_value=str(payload.get("preferred_value", "")),
        avoid_values=avoid_values,
        keywords=keywords,
        status=str(payload.get("status", "")),
    )
    return {"created": rule_id}


async def handle_update_learned_rule(
    _channels: DictationChannels, payload: Payload
) -> object:
    avoid_values, keywords = _rule_lists(payload)
    rule_id = int(payload.get("rule_id", 0))
    await asyncio.to_thread(
        update_learned_rule,
        rule_id=rule_id,
        preferred_value=str(payload.get("preferred_value", "")),
        avoid_values=avoid_values,
        keywords=keywords,
        status=str(payload.get("status", "")),
    )
    return {"updated": rule_id}


async def handle_delete_learned_rule(
    _channels: DictationChannels, payload: Payload
) -> object:
    rule_id = int(payload.get("rule_id", 0))
    deleted = await asyncio.to_thread(delete_learned_rule, rule_id)
    if not deleted:
        raise ValueError("learned rule does not exist")
    return {"deleted": rule_id}


async def handle_set_learned_rule_reviewed(
    _channels: DictationChannels, payload: Payload
) -> object:
    rule_id = int(payload.get("rule_id", 0))
    reviewed = payload.get("reviewed")
    if not isinstance(reviewed, bool):
        raise ValueError("reviewed must be a boolean")
    await asyncio.to_thread(set_learned_rule_reviewed, rule_id, reviewed)
    return {"updated": rule_id, "user_reviewed": reviewed}


async def handle_set_learned_rule_enabled(
    _channels: DictationChannels, payload: Payload
) -> object:
    rule_id = payload.get("rule_id")
    enabled = payload.get("enabled")
    if type(rule_id) is not int or not isinstance(enabled, bool):
        raise ValueError("invalid rule enabled request")
    status = await asyncio.to_thread(set_learned_rule_enabled, rule_id, enabled)
    return {"updated": rule_id, "status": status}


async def handle_clear_personalization(
    _channels: DictationChannels, _payload: Payload
) -> object:
    return await asyncio.to_thread(clear_personalization_data)
