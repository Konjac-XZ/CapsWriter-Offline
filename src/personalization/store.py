"""SQLite-backed correction journal and learned-rule store."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Iterable, Sequence

from pypinyin import Style, lazy_pinyin
from pypinyin.constants import PHRASES_DICT
from rapidfuzz import fuzz

from src.infra import state_db
from src.infra.runtime_logging import log_exception


ALLOWED_RULE_STATUSES = {"active", "disabled", "pending_conflict", "superseded"}
MINIMUM_EDIT_SIMILARITY = 0.5
_HAN_PATTERN = re.compile(r"[\u3400-\u9fff]")
_HAN_ONLY_PATTERN = re.compile(r"[\u3400-\u9fff]+")
_MAX_PHRASE_WIDTH = max(map(len, PHRASES_DICT), default=1)
_ASCII_KEYWORD_PATTERN = re.compile(r"[a-z0-9_+#.\-\s]+")
_ASCII_WORD_CHAR_PATTERN = re.compile(r"[a-z0-9_]")
_PUNCTUATION_TRANSLATION = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‛": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        "―": "-",
    }
)
_LOGGER = logging.getLogger("capswriter.personalization.store")


@dataclass(frozen=True, slots=True)
class CorrectionEvent:
    id: int
    session_id: str
    asr_text: str
    committed_text: str
    corrected_text: str
    event_revision: int
    processed_revision: int
    first_observed_at: float
    last_observed_at: float
    attempt_count: int
    polish_textbox_context: str | None = None
    polish_history_context: tuple[str, ...] = ()
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class RuleProposal:
    preferred_value: str
    avoid_values: tuple[str, ...]
    keywords: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RuleConflictEdit:
    id: int
    updated_at: float
    preferred_value: str
    avoid_values: tuple[str, ...]
    keywords: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReflectionOutcome:
    event_id: int
    event_revision: int
    classification: str
    proposal: RuleProposal | None


@dataclass(frozen=True, slots=True)
class RetrievedRule:
    id: int
    preferred_value: str
    avoid_values: tuple[str, ...]
    matched_keywords: tuple[str, ...]
    evidence_count: int
    score: float


@dataclass(slots=True)
class _RuleAccumulator:
    preferred_value: str
    avoid_values_json: str
    evidence_count: int
    matches: list[str] = field(default_factory=list)
    score: float = 0.0


def normalize_match_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    normalized = normalized.translate(_PUNCTUATION_TRANSLATION)
    return re.sub(r"\s+", " ", normalized).strip()


def _canonical_key(proposal: RuleProposal) -> str:
    payload = json.dumps(
        {
            "preferred": normalize_match_text(proposal.preferred_value),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _legacy_canonical_keys(preferred_value: str) -> tuple[str, ...]:
    """Recognize deletions recorded before rule categories were removed."""
    normalized = normalize_match_text(preferred_value)
    return tuple(
        hashlib.sha256(
            json.dumps(
                {"kind": kind, "preferred": normalized},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        for kind in (
            "terminology",
            "spelling",
            "casing",
            "punctuation",
            "formatting",
            "style",
            "avoidance",
        )
    )


def is_learnable_correction(committed_text: str, corrected_text: str) -> bool:
    """Return whether a tracked edit still resembles the committed speech span."""
    committed = committed_text.strip()
    corrected = corrected_text.strip()
    if not committed or not corrected or committed == corrected:
        return False
    longest = max(len(committed), len(corrected))
    shortest = min(len(committed), len(corrected))
    if longest <= 32 and shortest / longest >= 0.4:
        return True
    return SequenceMatcher(None, committed, corrected, autojunk=False).ratio() >= (
        MINIMUM_EDIT_SIMILARITY
    )


def record_correction(
    *,
    session_id: str,
    asr_text: str,
    polish_textbox_context: str | None = None,
    polish_history_context: Sequence[str] | None = None,
    committed_text: str,
    corrected_text: str,
    observed_at: float | None = None,
) -> bool:
    """Upsert the latest trusted correction for a committed TSF session."""
    committed = committed_text.strip()
    corrected = corrected_text.strip()
    if not session_id or not committed or not corrected:
        return False
    now = time.time() if observed_at is None else float(observed_at)
    history_context_json = _encode_history_context(polish_history_context)
    try:
        with state_db.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            existing = database.execute(
                "SELECT id, corrected_text, event_revision FROM correction_events "
                "WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is None:
                if corrected == committed:
                    database.commit()
                    return False
                database.execute(
                    "INSERT INTO correction_events("
                    "session_id, asr_text, polish_textbox_context, "
                    "polish_history_context_json, committed_text, "
                    "corrected_text, "
                    "event_revision, processed_revision, first_observed_at, "
                    "last_observed_at, attempt_count, next_attempt_at, lease_until"
                    ") VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 0, 0, 0)",
                    (
                        session_id,
                        asr_text.strip(),
                        polish_textbox_context,
                        history_context_json,
                        committed,
                        corrected,
                        0 if is_learnable_correction(committed, corrected) else 1,
                        now,
                        now,
                    ),
                )
            elif str(existing["corrected_text"]) != corrected:
                revision = int(existing["event_revision"]) + 1
                learnable = is_learnable_correction(committed, corrected)
                _retract_event_evidence(database, int(existing["id"]), now)
                database.execute(
                    "UPDATE correction_events SET asr_text = ?, "
                    "polish_textbox_context = COALESCE(?, polish_textbox_context), "
                    "polish_history_context_json = COALESCE(?, "
                    "polish_history_context_json), "
                    "committed_text = ?, corrected_text = ?, event_revision = ?, "
                    "last_observed_at = ?, "
                    "attempt_count = 0, next_attempt_at = 0, lease_until = 0, "
                    "last_error = NULL, processed_revision = CASE WHEN ? "
                    "THEN processed_revision ELSE ? END WHERE id = ?",
                    (
                        asr_text.strip(),
                        polish_textbox_context,
                        history_context_json,
                        committed,
                        corrected,
                        revision,
                        now,
                        learnable,
                        revision,
                        int(existing["id"]),
                    ),
                )
            database.commit()
        return True
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        log_exception(
            _LOGGER,
            "WARNING",
            "personalization.correction_persist_failed",
            "个性化纠错事件保存失败",
            exc,
            session_id=session_id,
        )
    return False


def _retract_event_evidence(
    database: sqlite3.Connection, event_id: int, now: float
) -> None:
    """Remove evidence from a correction revision that is no longer current."""
    rows = database.execute(
        "SELECT DISTINCT rule_id FROM rule_evidence WHERE correction_event_id = ?",
        (event_id,),
    ).fetchall()
    if not rows:
        return
    database.execute(
        "DELETE FROM rule_evidence WHERE correction_event_id = ?",
        (event_id,),
    )
    for row in rows:
        rule_id = int(row["rule_id"])
        rule = database.execute(
            "SELECT status, manual_override, avoid_values_json "
            "FROM learned_rules WHERE id = ?",
            (rule_id,),
        ).fetchone()
        if rule is None:
            continue
        evidence_count = int(
            database.execute(
                "SELECT COUNT(*) FROM rule_evidence WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()[0]
        )
        manual_override = bool(rule["manual_override"])
        if evidence_count == 0 and not manual_override:
            database.execute("DELETE FROM learned_rules WHERE id = ?", (rule_id,))
            continue
        database.execute(
            "UPDATE learned_rules SET evidence_count = ?, updated_at = ? WHERE id = ?",
            (evidence_count, now, rule_id),
        )
    _recheck_pending_conflicts(database, now)


def _recheck_pending_conflicts(database: sqlite3.Connection, now: float) -> None:
    """Activate pending rules once their opposing active rule is gone."""
    rows = database.execute(
        "SELECT id, preferred_value, avoid_values_json "
        "FROM learned_rules WHERE status = 'pending_conflict' "
        "ORDER BY created_at, id"
    ).fetchall()
    for row in rows:
        try:
            avoid_values = json.loads(str(row["avoid_values_json"]))
        except json.JSONDecodeError:
            continue
        if _find_conflicting_active_rules(
            database,
            rule_id=int(row["id"]),
            preferred_value=str(row["preferred_value"]),
            avoid_values=avoid_values,
        ):
            continue
        database.execute(
            "UPDATE learned_rules SET status = 'active', updated_at = ? WHERE id = ?",
            (now, int(row["id"])),
        )


def lease_due_corrections(
    *,
    now: float | None = None,
    settle_seconds: float = 30.0,
    batch_size: int = 6,
    lease_seconds: float = 180.0,
    ignore_retry_delay: bool = False,
) -> list[CorrectionEvent]:
    current_time = time.time() if now is None else float(now)
    cutoff = current_time - max(0.0, float(settle_seconds))
    limit = max(1, min(50, int(batch_size)))
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        retry_clause = "" if ignore_retry_delay else "AND next_attempt_at <= ? "
        parameters: tuple[float | int, ...] = (
            (cutoff, current_time, limit)
            if ignore_retry_delay
            else (cutoff, current_time, current_time, limit)
        )
        rows = database.execute(
            "SELECT id, session_id, asr_text, polish_textbox_context, "
            "polish_history_context_json, committed_text, "
            "corrected_text, event_revision, processed_revision, first_observed_at, "
            "last_observed_at, attempt_count, last_error FROM correction_events "
            "WHERE event_revision > processed_revision "
            "AND trim(corrected_text) <> '' "
            "AND corrected_text <> committed_text "
            "AND last_observed_at <= ? "
            f"{retry_clause}"
            "AND lease_until <= ? ORDER BY last_observed_at, id LIMIT ?",
            parameters,
        ).fetchall()
        if rows:
            lease_until = current_time + max(10.0, float(lease_seconds))
            database.executemany(
                "UPDATE correction_events SET lease_until = ? "
                "WHERE id = ? AND event_revision = ?",
                [
                    (lease_until, int(row["id"]), int(row["event_revision"]))
                    for row in rows
                ],
            )
        database.commit()
    return [_event_from_row(row) for row in rows]


def _event_from_row(row: sqlite3.Row) -> CorrectionEvent:
    return CorrectionEvent(
        id=int(row["id"]),
        session_id=str(row["session_id"]),
        asr_text=str(row["asr_text"]),
        polish_textbox_context=(
            str(row["polish_textbox_context"])
            if row["polish_textbox_context"] is not None
            else None
        ),
        polish_history_context=_decode_history_context(
            row["polish_history_context_json"]
        ),
        committed_text=str(row["committed_text"]),
        corrected_text=str(row["corrected_text"]),
        event_revision=int(row["event_revision"]),
        processed_revision=int(row["processed_revision"]),
        first_observed_at=float(row["first_observed_at"]),
        last_observed_at=float(row["last_observed_at"]),
        attempt_count=int(row["attempt_count"]),
        last_error=(str(row["last_error"]) if row["last_error"] is not None else None),
    )


def _encode_history_context(values: Sequence[str] | None) -> str | None:
    normalized = [value.strip() for value in values or () if value.strip()]
    if not normalized:
        return None
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def _decode_history_context(value: object) -> tuple[str, ...]:
    if not isinstance(value, str) or not value.strip():
        return ()
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        return ()
    if not isinstance(payload, list):
        return ()
    return tuple(
        text for item in payload if isinstance(item, str) and (text := item.strip())
    )


def release_correction_leases(events: Sequence[CorrectionEvent]) -> None:
    if not events:
        return
    with state_db.connection() as database:
        database.executemany(
            "UPDATE correction_events SET lease_until = 0 "
            "WHERE id = ? AND event_revision = ?",
            [(event.id, event.event_revision) for event in events],
        )
        database.commit()


def mark_correction_failure(
    events: Sequence[CorrectionEvent],
    error_type: str,
    *,
    error_detail: str | None = None,
    now: float | None = None,
    base_delay_seconds: float = 60.0,
    max_delay_seconds: float = 3600.0,
) -> None:
    if not events:
        return
    current_time = time.time() if now is None else float(now)
    safe_error_type = (error_type or "unknown").strip() or "unknown"
    safe_error_detail = " ".join(str(error_detail or "").split())
    failure_info = (
        f"{safe_error_type}: {safe_error_detail}"
        if safe_error_detail
        else safe_error_type
    )[:500]
    rows: list[tuple[int, float, str, int, int]] = []
    for event in events:
        attempts = event.attempt_count + 1
        delay = min(
            max(1.0, float(max_delay_seconds)),
            max(1.0, float(base_delay_seconds)) * (2 ** min(attempts - 1, 8)),
        )
        rows.append(
            (
                attempts,
                current_time + delay,
                failure_info,
                event.id,
                event.event_revision,
            )
        )
    with state_db.connection() as database:
        database.executemany(
            "UPDATE correction_events SET attempt_count = ?, next_attempt_at = ?, "
            "lease_until = 0, last_error = ? WHERE id = ? AND event_revision = ? "
            "AND processed_revision < event_revision",
            rows,
        )
        database.commit()


def discard_pending_corrections() -> dict[str, int]:
    """Acknowledge all pending revisions, including leased ones, without learning."""
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        cursor = database.execute(
            "UPDATE correction_events SET processed_revision = event_revision, "
            "attempt_count = 0, next_attempt_at = 0, lease_until = 0, last_error = NULL "
            "WHERE processed_revision < event_revision"
        )
        discarded = cursor.rowcount
        database.commit()
    _LOGGER.info("用户忽略全部待处理修正：%s 条", discarded)
    return {"discarded": discarded}


def apply_reflection_outcomes(
    events: Sequence[CorrectionEvent],
    outcomes: Sequence[ReflectionOutcome],
    *,
    now: float | None = None,
) -> tuple[int, int, int]:
    """Atomically store valid outcomes and acknowledge unchanged event revisions."""
    current_time = time.time() if now is None else float(now)
    event_by_key = {(event.id, event.event_revision): event for event in events}
    outcome_by_key: dict[tuple[int, int], list[ReflectionOutcome]] = {}
    for outcome in outcomes:
        key = (outcome.event_id, outcome.event_revision)
        matching = outcome_by_key.setdefault(key, [])
        if matching and (
            outcome.classification != "rule"
            or any(previous.classification != "rule" for previous in matching)
        ):
            raise ValueError(
                "reflection event has conflicting or duplicate classifications"
            )
        matching.append(outcome)
    if set(outcome_by_key) != set(event_by_key):
        raise ValueError("reflection response does not cover the leased event batch")

    applied = 0
    stale = 0
    stored_rules = 0
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        for key, event in event_by_key.items():
            row = database.execute(
                "SELECT event_revision, processed_revision FROM correction_events WHERE id = ?",
                (event.id,),
            ).fetchone()
            if (
                row is None
                or int(row["event_revision"]) != event.event_revision
                or int(row["processed_revision"]) >= event.event_revision
            ):
                stale += 1
                continue

            for outcome in outcome_by_key[key]:
                if outcome.proposal is not None and _upsert_rule(
                    database, event, outcome.proposal, current_time
                ):
                    stored_rules += 1
            database.execute(
                "UPDATE correction_events SET processed_revision = ?, "
                "attempt_count = 0, next_attempt_at = 0, lease_until = 0, "
                "last_error = NULL WHERE id = ? AND event_revision = ?",
                (event.event_revision, event.id, event.event_revision),
            )
            applied += 1
        database.commit()
    return applied, stale, stored_rules


def _upsert_rule(
    database: sqlite3.Connection,
    event: CorrectionEvent,
    proposal: RuleProposal,
    now: float,
) -> int | None:
    canonical_key = _canonical_key(proposal)
    suppression_keys = (
        canonical_key,
        *_legacy_canonical_keys(proposal.preferred_value),
    )
    if database.execute(
        "SELECT 1 FROM rule_suppressions WHERE canonical_key IN "
        f"({','.join('?' for _ in suppression_keys)})",
        suppression_keys,
    ).fetchone():
        return None
    stored_avoid_values = _dedupe_values(proposal.avoid_values)
    keyword_values = _rule_trigger_values(proposal, stored_avoid_values)
    if not any(_valid_keyword(value) for value in keyword_values):
        return None
    existing = database.execute(
        "SELECT id, evidence_count, avoid_values_json, manual_override, status "
        "FROM learned_rules "
        "WHERE canonical_key = ?",
        (canonical_key,),
    ).fetchone()
    if existing is not None and bool(existing["manual_override"]):
        return None
    old_avoid_values: list[str] = []
    if existing is None:
        cursor = database.execute(
            "INSERT INTO learned_rules("
            "canonical_key, preferred_value, avoid_values_json, confidence, "
            "status, evidence_count, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, 'active', 0, ?, ?)",
            (
                canonical_key,
                proposal.preferred_value,
                json.dumps(stored_avoid_values, ensure_ascii=False),
                1.0,
                now,
                now,
            ),
        )
        if cursor.lastrowid is None:
            raise sqlite3.DatabaseError("rule insert did not return an id")
        rule_id = int(cursor.lastrowid)
    else:
        rule_id = int(existing["id"])
        try:
            old_avoid_values = json.loads(str(existing["avoid_values_json"]))
        except json.JSONDecodeError:
            old_avoid_values = []
        merged_avoid_values = _dedupe_values(
            (
                *(str(value) for value in old_avoid_values if isinstance(value, str)),
                *proposal.avoid_values,
            )
        )
        stored_avoid_values = merged_avoid_values
        database.execute(
            "UPDATE learned_rules SET preferred_value = ?, "
            "avoid_values_json = ?, updated_at = ? WHERE id = ?",
            (
                proposal.preferred_value,
                json.dumps(merged_avoid_values, ensure_ascii=False),
                now,
                rule_id,
            ),
        )

    database.execute(
        "INSERT OR IGNORE INTO rule_evidence("
        "rule_id, correction_event_id, event_revision, committed_text, "
        "corrected_text, observed_at) VALUES(?, ?, ?, ?, ?, ?)",
        (
            rule_id,
            event.id,
            event.event_revision,
            event.committed_text,
            event.corrected_text,
            event.last_observed_at,
        ),
    )
    evidence_count = int(
        database.execute(
            "SELECT COUNT(*) AS count FROM rule_evidence WHERE rule_id = ?",
            (rule_id,),
        ).fetchone()["count"]
    )
    conflicts = _find_conflicting_active_rules(
        database,
        rule_id=rule_id,
        preferred_value=proposal.preferred_value,
        avoid_values=stored_avoid_values,
    )
    status = (
        "disabled"
        if existing is not None and existing["status"] == "disabled"
        else "pending_conflict"
        if conflicts
        else "active"
    )
    database.execute(
        "UPDATE learned_rules SET evidence_count = ?, status = ?, "
        "updated_at = ? WHERE id = ?",
        (evidence_count, status, now, rule_id),
    )

    keyword_values = _rule_trigger_values(proposal, stored_avoid_values)
    old_keywords = {
        str(row["normalized_keyword"])
        for row in database.execute(
            "SELECT normalized_keyword FROM rule_keywords WHERE rule_id = ?",
            (rule_id,),
        )
    }
    added_avoid = existing is not None and len(stored_avoid_values) > len(
        _dedupe_values(value for value in old_avoid_values if isinstance(value, str))
    )
    added_keyword = existing is not None and any(
        _valid_keyword(keyword) and normalize_match_text(keyword) not in old_keywords
        for keyword in keyword_values
    )
    database.executemany(
        "INSERT INTO rule_keywords("
        "rule_id, keyword, normalized_keyword, weight) VALUES(?, ?, ?, 1) "
        "ON CONFLICT(rule_id, normalized_keyword) DO UPDATE SET "
        "keyword = excluded.keyword, weight = MAX(weight, excluded.weight)",
        [
            (rule_id, keyword, normalize_match_text(keyword))
            for keyword in keyword_values
            if _valid_keyword(keyword)
        ],
    )
    if added_avoid or added_keyword:
        database.execute(
            "UPDATE learned_rules SET user_reviewed = 0 WHERE id = ?",
            (rule_id,),
        )
    _recheck_pending_conflicts(database, now)
    return rule_id


def _find_conflicting_active_rules(
    database: sqlite3.Connection,
    *,
    rule_id: int,
    preferred_value: str,
    avoid_values: Sequence[str],
) -> list[tuple[int, bool]]:
    rows = database.execute(
        "SELECT id, preferred_value, avoid_values_json, manual_override "
        "FROM learned_rules WHERE status = 'active' AND id <> ?",
        (rule_id,),
    ).fetchall()
    conflicts: list[tuple[int, bool]] = []
    for row in rows:
        try:
            existing_avoid_raw = json.loads(str(row["avoid_values_json"]))
        except json.JSONDecodeError:
            existing_avoid_raw = []
        existing_avoid = [
            value for value in existing_avoid_raw if isinstance(value, str)
        ]
        if _describe_rule_conflict(
            preferred_value, avoid_values, str(row["preferred_value"]), existing_avoid
        ):
            conflicts.append((int(row["id"]), bool(row["manual_override"])))
    return conflicts


def _rule_trigger_values(
    proposal: RuleProposal,
    avoid_values: Sequence[str],
) -> tuple[str, ...]:
    return _dedupe_values(proposal.keywords or avoid_values)


def _dedupe_values(values: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = value.strip()
        normalized = normalize_match_text(cleaned)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(cleaned)
    return tuple(result)


def _valid_keyword(value: str) -> bool:
    normalized = normalize_match_text(value)
    if not normalized or len(normalized) > 80:
        return False
    if all(
        char.isspace() or unicodedata.category(char).startswith("P")
        for char in normalized
    ):
        return False
    if len(normalized) >= 2:
        return True
    return normalized in {"r", "c"}


def search_rules(
    asr_text: str,
    textbox_context: str | None = None,
    *,
    max_results: int = 5,
    fuzzy_enabled: bool = True,
    pinyin_enabled: bool = True,
) -> list[RetrievedRule]:
    normalized_asr = normalize_match_text(asr_text)
    normalized_context = normalize_match_text(textbox_context or "")
    if not normalized_asr and not normalized_context:
        return []
    with state_db.connection() as database:
        rows = database.execute(
            "SELECT p.id, p.preferred_value, p.avoid_values_json, "
            "p.evidence_count, k.keyword, "
            "k.weight FROM learned_rules p "
            "JOIN rule_keywords k ON k.rule_id = p.id "
            "WHERE p.status = 'active' "
            "ORDER BY p.id, k.normalized_keyword",
        ).fetchall()

    # Normalize legacy keywords on read. Different rules can share a trigger.
    keywords = {row["keyword"]: normalize_match_text(row["keyword"]) for row in rows}
    triggers = set(keywords.values())
    asr_scores = {
        word: _keyword_match_strength(word, normalized_asr, fuzzy_enabled=fuzzy_enabled)
        for word in triggers
    }
    if pinyin_enabled and normalized_asr:
        unmatched = (word for word, score in asr_scores.items() if not score)
        for word in _pinyin_matches(unmatched, normalized_asr):
            asr_scores[word] = 0.88
    context_scores = (
        {
            word: _keyword_match_strength(
                word, normalized_context, fuzzy_enabled=fuzzy_enabled
            )
            for word in triggers
        }
        if normalized_context
        else {}
    )

    grouped: dict[int, _RuleAccumulator] = {}
    for row in rows:
        keyword = str(row["keyword"])
        normalized_keyword = keywords[keyword]
        asr_strength = asr_scores[normalized_keyword]
        context_strength = context_scores.get(normalized_keyword, 0.0)
        if asr_strength <= 0 and context_strength <= 0:
            continue
        rule_id = int(row["id"])
        if rule_id not in grouped:
            grouped[rule_id] = _RuleAccumulator(
                preferred_value=str(row["preferred_value"]),
                avoid_values_json=str(row["avoid_values_json"]),
                evidence_count=int(row["evidence_count"]),
            )
        entry = grouped[rule_id]
        entry.matches.append(keyword)
        specificity = min(2.0, len(normalized_keyword) / 8.0)
        entry.score += (
            (3.0 * asr_strength)
            + (1.25 * context_strength)
            + float(row["weight"])
            + specificity
        )

    results: list[RetrievedRule] = []
    for rule_id, entry in grouped.items():
        try:
            avoid_values_raw = json.loads(entry.avoid_values_json)
        except json.JSONDecodeError:
            avoid_values_raw = []
        avoid_values = tuple(
            str(value) for value in avoid_values_raw if isinstance(value, str)
        )
        evidence_count = entry.evidence_count
        score = entry.score + (0.25 * math.log1p(evidence_count))
        results.append(
            RetrievedRule(
                id=rule_id,
                preferred_value=entry.preferred_value,
                avoid_values=avoid_values,
                matched_keywords=_dedupe_values(entry.matches),
                evidence_count=evidence_count,
                score=score,
            )
        )
    results.sort(key=lambda item: (-item.score, item.id))
    return results[: max(1, min(20, int(max_results)))]


def record_rule_usage(rule_ids: Sequence[int], *, now: float | None = None) -> None:
    """Count rules included in a successful polish request."""
    unique_ids = tuple(dict.fromkeys(rule_ids))
    if not unique_ids:
        return
    matched_at = time.time() if now is None else float(now)
    with state_db.connection() as database:
        database.executemany(
            "UPDATE learned_rules SET last_matched_at = ?, "
            "match_count = match_count + 1 WHERE id = ? AND status = 'active'",
            [(matched_at, rule_id) for rule_id in unique_ids],
        )
        database.commit()


def _keyword_matches(keyword: str, text: str) -> bool:
    if not keyword or not text:
        return False
    if re.fullmatch(r"[a-z0-9_+#.\-]+", keyword):
        return (
            re.search(
                rf"(?<![a-z0-9_]){re.escape(keyword)}(?![a-z0-9_])",
                text,
            )
            is not None
        )
    return keyword in text


def _keyword_match_strength(
    keyword: str,
    text: str,
    *,
    fuzzy_enabled: bool,
) -> float:
    if not keyword or not text:
        return 0.0
    if _keyword_matches(keyword, text):
        return 1.0
    if _separator_flexible_matches(keyword, text):
        return 0.97
    if fuzzy_enabled:
        fuzzy_score = _fuzzy_keyword_score(keyword, text)
        if fuzzy_score > 0:
            return 0.70 + (0.30 * fuzzy_score)
    return 0.0


def _separator_flexible_matches(keyword: str, text: str) -> bool:
    """Match ASCII technical phrases across spaces, hyphens, and underscores."""
    if _ASCII_KEYWORD_PATTERN.fullmatch(keyword) is None:
        return False
    parts = [part for part in re.split(r"[\s_-]+", keyword) if part]
    if len(parts) < 2:
        return False
    pattern = r"(?<![a-z0-9_])" + r"[\s_-]*".join(re.escape(part) for part in parts)
    pattern += r"(?![a-z0-9_])"
    return re.search(pattern, text) is not None


def _fuzzy_keyword_score(keyword: str, text: str) -> float:
    threshold = _fuzzy_threshold(keyword)
    if threshold is None:
        return 0.0
    alignment = fuzz.partial_ratio_alignment(keyword, text)
    if alignment is None or alignment.score < threshold:
        return 0.0
    if _ASCII_KEYWORD_PATTERN.fullmatch(keyword) is not None:
        if alignment.dest_start > 0 and _ASCII_WORD_CHAR_PATTERN.fullmatch(
            text[alignment.dest_start - 1]
        ):
            return 0.0
        if alignment.dest_end < len(text) and _ASCII_WORD_CHAR_PATTERN.fullmatch(
            text[alignment.dest_end]
        ):
            return 0.0
    return float(alignment.score) / 100.0


def _fuzzy_threshold(keyword: str) -> float | None:
    visible_length = sum(char.isalnum() for char in keyword)
    han_length = len(_HAN_PATTERN.findall(keyword))
    if visible_length <= 0:
        return None
    if _ASCII_KEYWORD_PATTERN.fullmatch(keyword) is not None:
        if visible_length <= 5:
            return None
        if visible_length <= 8:
            threshold = 94.0
        elif visible_length <= 12:
            threshold = 90.0
        else:
            threshold = 87.0
    elif han_length == visible_length:
        if han_length <= 3:
            return None
        if han_length <= 5:
            threshold = 92.0
        elif han_length <= 8:
            threshold = 88.0
        else:
            threshold = 85.0
    else:
        if visible_length <= 5:
            return None
        threshold = 92.0 if visible_length <= 10 else 88.0
    return threshold


@lru_cache(maxsize=4096)
def _keyword_pinyin(keyword: str) -> tuple[str, ...]:
    # Cache by immutable keyword text, never by a mutable rule ID.
    return tuple(lazy_pinyin(keyword, style=Style.NORMAL, strict=False))


def _pinyin_matches(keywords: Iterable[str], text: str) -> set[str]:
    """Scan each window length once. Preserve phrase-dependent polyphonic readings."""
    pending: dict[int, dict[tuple[str, ...], list[str]]] = {}
    max_run = max((len(m[0]) for m in _HAN_ONLY_PATTERN.finditer(text)), default=0)
    for word in keywords:
        if 4 <= len(word) <= max_run and _HAN_ONLY_PATTERN.fullmatch(word):
            index = pending.setdefault(len(word), {})
            index.setdefault(_keyword_pinyin(word), []).append(word)
    matches: set[str] = set()
    if not pending:
        return matches
    # A window starts with a single character or a dictionary phrase. Include
    # both, even when a longer match exists: e.g. 重庆 and 重 have different
    # readings. A candidate must still pass the original full-window check.
    initials = {key[0] for index in pending.values() for key in index if key}
    prefix_limit = min(max(pending), _MAX_PHRASE_WIDTH)

    @lru_cache(maxsize=1024)
    def reading(value: str) -> tuple[str, ...]:
        return tuple(lazy_pinyin(value, style=Style.NORMAL, strict=False))

    # These caches are local to this request. Never keep transcript windows
    # in the shared keyword cache, or retain every substring of a long input.
    @lru_cache(maxsize=1024)
    def possible_start(prefix: str) -> bool:
        for size in range(1, len(prefix) + 1):
            part = prefix[:size]
            if size == 1 or part in PHRASES_DICT:
                sound = reading(part)
                if not sound or sound[0] in initials:
                    return True
        return False

    minimum = min(pending)
    for match in _HAN_ONLY_PATTERN.finditer(text):
        run = match.group(0)
        for start in range(len(run) - minimum + 1):
            if not possible_start(run[start : start + prefix_limit]):
                continue
            for width, index in tuple(pending.items()):
                if start + width > len(run):
                    continue
                if found := index.pop(reading(run[start : start + width]), None):
                    matches.update(found)
                    if not index:
                        del pending[width]
                        if not pending:
                            return matches
    return matches


def record_reflection_run(
    *,
    started_at: float,
    provider: str,
    model: str,
    event_count: int,
    outcome: str,
    completed_at: float | None = None,
    response_hash: str | None = None,
    error_type: str | None = None,
) -> None:
    with state_db.connection() as database:
        database.execute(
            "INSERT INTO reflection_runs("
            "started_at, completed_at, provider, model, event_count, outcome, "
            "response_hash, error_type) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (
                started_at,
                completed_at,
                provider,
                model,
                event_count,
                outcome,
                response_hash,
                error_type,
            ),
        )
        database.commit()


def get_reflection_store_snapshot(
    *, now: float | None = None, settle_seconds: float = 0.0
) -> dict[str, object]:
    """Return non-sensitive reflection queue and recent-run diagnostics for the GUI."""
    current_time = time.time() if now is None else float(now)
    cutoff = current_time - max(0.0, float(settle_seconds))
    with state_db.connection() as database:
        counts = database.execute(
            "SELECT "
            "COUNT(*) AS total, "
            "SUM(CASE WHEN processed_revision < event_revision THEN 1 ELSE 0 END) "
            "AS pending, "
            "SUM(CASE WHEN processed_revision < event_revision "
            "AND trim(corrected_text) <> '' AND corrected_text <> committed_text "
            "AND last_observed_at <= ? "
            "AND next_attempt_at <= ? AND lease_until <= ? THEN 1 ELSE 0 END) "
            "AS due, "
            "SUM(CASE WHEN processed_revision < event_revision "
            "AND lease_until > ? THEN 1 ELSE 0 END) AS leased "
            "FROM correction_events",
            (cutoff, current_time, current_time, current_time),
        ).fetchone()
        rule_counts = database.execute(
            "SELECT status, COUNT(*) AS count FROM learned_rules GROUP BY status"
        ).fetchall()
        latest_run = database.execute(
            "SELECT started_at, completed_at, provider, model, event_count, "
            "outcome, error_type FROM reflection_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()

    rules = {str(row["status"]): int(row["count"]) for row in rule_counts}
    latest = (
        {
            "started_at": float(latest_run["started_at"]),
            "completed_at": (
                float(latest_run["completed_at"])
                if latest_run["completed_at"] is not None
                else None
            ),
            "provider": str(latest_run["provider"]),
            "model": str(latest_run["model"]),
            "event_count": int(latest_run["event_count"]),
            "outcome": str(latest_run["outcome"]),
            "error_type": (
                str(latest_run["error_type"])
                if latest_run["error_type"] is not None
                else None
            ),
        }
        if latest_run is not None
        else None
    )
    return {
        "corrections": {
            "total": int(counts["total"] or 0),
            "pending": int(counts["pending"] or 0),
            "due": int(counts["due"] or 0),
            "leased": int(counts["leased"] or 0),
        },
        "rules": rules,
        "latest_run": latest,
    }


def get_learned_rules_snapshot(
    *,
    limit: int = 500,
    offset: int = 0,
    status: str = "all",
    review: str = "all",
    sort: str = "usage_desc",
    query: str = "",
) -> dict[str, object]:
    """Return learned rule details for the private, on-demand GUI view."""
    safe_limit = max(1, min(500, int(limit)))
    safe_offset = max(0, int(offset))
    safe_status = status.strip().lower()
    if safe_status != "all" and safe_status not in ALLOWED_RULE_STATUSES:
        raise ValueError("unsupported rule status")
    safe_review = review.strip().lower()
    if safe_review not in {"all", "reviewed", "unreviewed"}:
        raise ValueError("unsupported rule review")
    order_by = {
        "usage_desc": "match_count DESC, updated_at DESC, id DESC",
        "updated_desc": "updated_at DESC, id DESC",
        "preferred_asc": "preferred_value COLLATE NOCASE ASC, id ASC",
    }.get(sort.strip().lower())
    if order_by is None:
        raise ValueError("unsupported rule sort")
    conditions: list[str] = []
    query_parameters: list[object] = []
    if safe_status != "all":
        conditions.append("status = ?")
        query_parameters.append(safe_status)
    if safe_review != "all":
        conditions.append("user_reviewed = ?")
        query_parameters.append(1 if safe_review == "reviewed" else 0)
    safe_query = query.strip()[:200]
    if safe_query:
        escaped_query = (
            safe_query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        query_pattern = f"%{escaped_query}%"
        conditions.append(
            "(preferred_value LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "OR avoid_values_json LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "OR EXISTS ("
            "SELECT 1 FROM rule_keywords "
            "WHERE rule_id = learned_rules.id "
            "AND keyword LIKE ? ESCAPE '\\' COLLATE NOCASE"
            "))"
        )
        query_parameters.extend((query_pattern, query_pattern, query_pattern))
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with state_db.connection() as database:
        total = int(
            database.execute("SELECT COUNT(*) FROM learned_rules").fetchone()[0]
        )
        filtered_total = int(
            database.execute(
                f"SELECT COUNT(*) FROM learned_rules {where_clause}",
                tuple(query_parameters),
            ).fetchone()[0]
        )
        rows = database.execute(
            "SELECT id, preferred_value, avoid_values_json, "
            "status, user_reviewed, evidence_count, created_at, updated_at, last_matched_at, "
            "match_count FROM learned_rules "
            f"{where_clause} ORDER BY {order_by} LIMIT ? OFFSET ?",
            (*query_parameters, safe_limit, safe_offset),
        ).fetchall()
        rule_ids = [int(row["id"]) for row in rows]
        keywords_by_rule: dict[int, list[str]] = {rule_id: [] for rule_id in rule_ids}
        if rule_ids:
            placeholders = ",".join("?" for _ in rule_ids)
            keyword_rows = database.execute(
                "SELECT rule_id, keyword FROM rule_keywords "
                f"WHERE rule_id IN ({placeholders}) "
                "ORDER BY rule_id, weight DESC, normalized_keyword",
                rule_ids,
            ).fetchall()
            for keyword_row in keyword_rows:
                rule_id = int(keyword_row["rule_id"])
                keywords_by_rule[rule_id].append(str(keyword_row["keyword"]))

    items: list[dict[str, object]] = []
    for row in rows:
        try:
            parsed_avoid_values = json.loads(str(row["avoid_values_json"]))
        except (json.JSONDecodeError, TypeError):
            parsed_avoid_values = []
        avoid_values = (
            [str(value) for value in parsed_avoid_values if str(value).strip()]
            if isinstance(parsed_avoid_values, list)
            else []
        )
        rule_id = int(row["id"])
        items.append(
            {
                "id": rule_id,
                "preferred_value": str(row["preferred_value"]),
                "avoid_values": avoid_values,
                "keywords": keywords_by_rule.get(rule_id, []),
                "status": str(row["status"]),
                "user_reviewed": bool(row["user_reviewed"]),
                "evidence_count": int(row["evidence_count"]),
                "created_at": float(row["created_at"]),
                "updated_at": float(row["updated_at"]),
                "last_matched_at": (
                    float(row["last_matched_at"])
                    if row["last_matched_at"] is not None
                    else None
                ),
                "match_count": int(row["match_count"]),
            }
        )
    return {"total": total, "filtered_total": filtered_total, "items": items}


def _prepare_manual_rule(
    *,
    preferred_value: str,
    avoid_values: Sequence[str],
    keywords: Sequence[str],
    status: str,
) -> tuple[str, str, tuple[str, ...], tuple[str, ...], str, tuple[str, ...]]:
    safe_status = status.strip().lower()
    safe_preferred = preferred_value.strip()
    if safe_status not in {"active", "disabled"}:
        raise ValueError("manual rule status must be active or disabled")
    if not safe_preferred or len(safe_preferred) > 200:
        raise ValueError("preferred_value must contain 1 to 200 characters")
    safe_avoid = _validated_values(avoid_values, max_items=8, max_chars=80)
    safe_keywords = _validated_values(keywords, max_items=12, max_chars=80)
    triggers = tuple(
        value for value in (safe_keywords or safe_avoid) if _valid_keyword(value)
    )
    if not triggers:
        raise ValueError("rule must contain a valid retrieval trigger")
    proposal = RuleProposal(safe_preferred, safe_avoid, safe_keywords)
    return (
        safe_status,
        safe_preferred,
        safe_avoid,
        safe_keywords,
        _canonical_key(proposal),
        triggers,
    )


def create_learned_rule(
    *,
    preferred_value: str,
    avoid_values: Sequence[str],
    keywords: Sequence[str],
    status: str,
) -> int:
    """Create a manually managed rule."""
    safe_status, safe_preferred, safe_avoid, _, key, triggers = _prepare_manual_rule(
        preferred_value=preferred_value,
        avoid_values=avoid_values,
        keywords=keywords,
        status=status,
    )
    now = time.time()
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        if database.execute(
            "SELECT 1 FROM learned_rules WHERE canonical_key = ?", (key,)
        ).fetchone():
            raise ValueError("another learned rule already uses this value")
        cursor = database.execute(
            "INSERT INTO learned_rules("
            "canonical_key, preferred_value, avoid_values_json, confidence, "
            "status, manual_override, user_reviewed, evidence_count, created_at, updated_at) "
            "VALUES(?, ?, ?, 1, ?, 1, 1, 0, ?, ?)",
            (
                key,
                safe_preferred,
                json.dumps(safe_avoid, ensure_ascii=False),
                safe_status,
                now,
                now,
            ),
        )
        rule_id = int(cursor.lastrowid or 0)
        database.executemany(
            "INSERT INTO rule_keywords("
            "rule_id, keyword, normalized_keyword, weight) VALUES(?, ?, ?, 1)",
            [(rule_id, value, normalize_match_text(value)) for value in triggers],
        )
        database.executemany(
            "DELETE FROM rule_suppressions WHERE canonical_key = ?",
            [(value,) for value in (key, *_legacy_canonical_keys(safe_preferred))],
        )
        if safe_status == "active":
            conflicts = _find_conflicting_active_rules(
                database,
                rule_id=rule_id,
                preferred_value=safe_preferred,
                avoid_values=safe_avoid,
            )
            if conflicts:
                database.execute(
                    "UPDATE learned_rules SET status = 'pending_conflict' WHERE id = ?",
                    (rule_id,),
                )
        database.commit()
    return rule_id


def set_learned_rule_reviewed(rule_id: int, reviewed: bool) -> None:
    """Set the user review flag."""
    if int(rule_id) <= 0 or not isinstance(reviewed, bool):
        raise ValueError("invalid rule review request")
    with state_db.connection() as database:
        cursor = database.execute(
            "UPDATE learned_rules SET user_reviewed = ? WHERE id = ?",
            (int(reviewed), int(rule_id)),
        )
        if cursor.rowcount != 1:
            raise ValueError("learned rule does not exist")
        database.commit()


def set_learned_rule_enabled(rule_id: int, enabled: bool) -> str:
    """Toggle a rule without rewriting its content, routing reversals to review."""
    if type(rule_id) is not int or rule_id <= 0 or not isinstance(enabled, bool):
        raise ValueError("invalid rule enabled request")
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute(
            "SELECT status, preferred_value, avoid_values_json "
            "FROM learned_rules WHERE id = ?",
            (rule_id,),
        ).fetchone()
        if row is None:
            raise ValueError("learned rule does not exist")
        current_status = str(row["status"])
        if enabled and current_status not in {"active", "pending_conflict"}:
            conflicts = _find_conflicting_active_rules(
                database,
                rule_id=rule_id,
                preferred_value=str(row["preferred_value"]),
                avoid_values=json.loads(str(row["avoid_values_json"])),
            )
            next_status = "pending_conflict" if conflicts else "active"
        elif not enabled and current_status == "active":
            next_status = "disabled"
        else:
            next_status = current_status
        if next_status != current_status:
            now = time.time()
            database.execute(
                "UPDATE learned_rules SET status = ?, manual_override = 1, "
                "updated_at = ? WHERE id = ?",
                (next_status, now, rule_id),
            )
            _recheck_pending_conflicts(database, now)
            row = database.execute(
                "SELECT status FROM learned_rules WHERE id = ?", (rule_id,)
            ).fetchone()
            if row is not None:
                next_status = str(row["status"])
        database.commit()
    return next_status


def update_learned_rule(
    *,
    rule_id: int,
    preferred_value: str,
    avoid_values: Sequence[str],
    keywords: Sequence[str],
    status: str,
) -> None:
    """Update a rule and its retrieval triggers atomically."""
    safe_id = int(rule_id)
    if safe_id <= 0:
        raise ValueError("rule_id must be positive")
    _, safe_preferred, safe_avoid, _, key, triggers = _prepare_manual_rule(
        preferred_value=preferred_value,
        avoid_values=avoid_values,
        keywords=keywords,
        status="active",
    )
    safe_status = status.strip().lower()
    if safe_status not in ALLOWED_RULE_STATUSES:
        raise ValueError("invalid learned rule status")
    now = time.time()
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute(
            "SELECT canonical_key, avoid_values_json, status "
            "FROM learned_rules WHERE id = ?",
            (safe_id,),
        ).fetchone()
        if row is None:
            raise ValueError("learned rule does not exist")
        if (
            safe_status in {"pending_conflict", "superseded"}
            and row["status"] != safe_status
        ):
            raise ValueError("rule status changed; reload it before editing")
        if database.execute(
            "SELECT 1 FROM learned_rules WHERE canonical_key = ? AND id <> ?",
            (key, safe_id),
        ).fetchone():
            raise ValueError("another learned rule already uses this value")
        old_avoid = json.loads(str(row["avoid_values_json"]))
        old_terms = {normalize_match_text(str(v)) for v in old_avoid}
        old_terms.update(
            str(item["normalized_keyword"])
            for item in database.execute(
                "SELECT normalized_keyword FROM rule_keywords WHERE rule_id = ?",
                (safe_id,),
            )
        )
        added_terms = any(
            normalize_match_text(value) not in old_terms
            for value in (*safe_avoid, *triggers)
        )
        database.execute(
            "UPDATE learned_rules SET canonical_key = ?, preferred_value = ?, "
            "avoid_values_json = ?, status = ?, manual_override = 1, "
            "user_reviewed = CASE WHEN ? THEN 0 ELSE user_reviewed END, "
            "updated_at = ? WHERE id = ?",
            (
                key,
                safe_preferred,
                json.dumps(safe_avoid, ensure_ascii=False),
                safe_status,
                int(added_terms),
                now,
                safe_id,
            ),
        )
        database.execute("DELETE FROM rule_keywords WHERE rule_id = ?", (safe_id,))
        database.executemany(
            "INSERT INTO rule_keywords("
            "rule_id, keyword, normalized_keyword, weight) VALUES(?, ?, ?, 1)",
            [(safe_id, value, normalize_match_text(value)) for value in triggers],
        )
        old_key = str(row["canonical_key"])
        if old_key != key:
            database.execute(
                "INSERT OR IGNORE INTO rule_suppressions(canonical_key, created_at) "
                "VALUES(?, ?)",
                (old_key, now),
            )
        database.execute(
            "DELETE FROM rule_suppressions WHERE canonical_key = ?", (key,)
        )
        if safe_status == "active" and _find_conflicting_active_rules(
            database,
            rule_id=safe_id,
            preferred_value=safe_preferred,
            avoid_values=safe_avoid,
        ):
            database.execute(
                "UPDATE learned_rules SET status = 'pending_conflict' WHERE id = ?",
                (safe_id,),
            )
        _recheck_pending_conflicts(database, now)
        database.commit()


def delete_learned_rule(rule_id: int) -> bool:
    """Delete a rule and suppress relearning the same target."""
    safe_id = int(rule_id)
    if safe_id <= 0:
        raise ValueError("rule_id must be positive")
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute(
            "SELECT canonical_key FROM learned_rules WHERE id = ?", (safe_id,)
        ).fetchone()
        if row is None:
            database.commit()
            return False
        database.execute(
            "INSERT OR IGNORE INTO rule_suppressions(canonical_key, created_at) "
            "VALUES(?, ?)",
            (str(row["canonical_key"]), time.time()),
        )
        database.execute("DELETE FROM learned_rules WHERE id = ?", (safe_id,))
        _recheck_pending_conflicts(database, time.time())
        database.commit()
    return True


def resolve_rule_conflict(rule_id: int, action: str) -> None:
    """Resolve a pending reversal within one write transaction."""
    if action not in {"use_new", "keep_old", "later"}:
        raise ValueError("unsupported conflict action")
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute(
            "SELECT id, canonical_key, preferred_value, avoid_values_json "
            "FROM learned_rules WHERE id = ? AND status = 'pending_conflict'",
            (int(rule_id),),
        ).fetchone()
        if row is None:
            raise ValueError("pending conflict does not exist")
        if action == "later":
            database.commit()
            return
        if action == "keep_old":
            database.execute(
                "INSERT OR IGNORE INTO rule_suppressions(canonical_key, created_at) "
                "VALUES(?, ?)",
                (str(row["canonical_key"]), time.time()),
            )
            database.execute("DELETE FROM learned_rules WHERE id = ?", (int(rule_id),))
        else:
            avoid = json.loads(str(row["avoid_values_json"]))
            conflicts = _find_conflicting_active_rules(
                database,
                rule_id=int(rule_id),
                preferred_value=str(row["preferred_value"]),
                avoid_values=avoid,
            )
            database.executemany(
                "UPDATE learned_rules SET status = 'superseded', updated_at = ? "
                "WHERE id = ?",
                [(time.time(), conflict_id) for conflict_id, _ in conflicts],
            )
            database.execute(
                "UPDATE learned_rules SET status = 'active', user_reviewed = 1, "
                "updated_at = ? WHERE id = ?",
                (time.time(), int(rule_id)),
            )
        _recheck_pending_conflicts(database, time.time())
        database.commit()


def save_rule_conflict_edits(
    rule_id: int,
    new_rule: RuleConflictEdit,
    old_rules: Sequence[RuleConflictEdit],
) -> None:
    """Save both sides of a conflict and activate them if the reversal is gone."""
    if rule_id <= 0 or new_rule.id != rule_id or not old_rules:
        raise ValueError("invalid conflict edit")
    edits = (new_rule, *old_rules)
    ids = [edit.id for edit in edits]
    if any(rule_id <= 0 for rule_id in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid conflict rule ids")
    prepared = {
        edit.id: _prepare_manual_rule(
            preferred_value=edit.preferred_value,
            avoid_values=edit.avoid_values,
            keywords=edit.keywords,
            status="active",
        )
        for edit in edits
    }
    final_keys = [values[4] for values in prepared.values()]
    if len(set(final_keys)) != len(final_keys):
        raise ValueError("edited rules must have different preferred values")

    now = time.time()
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        rows = database.execute(
            "SELECT id, canonical_key, preferred_value, avoid_values_json, "
            "status, updated_at FROM learned_rules "
            f"WHERE id IN ({','.join('?' for _ in ids)})",
            ids,
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        if set(by_id) != set(ids) or any(
            not math.isfinite(edit.updated_at)
            or float(by_id[edit.id]["updated_at"]) != edit.updated_at
            or by_id[edit.id]["status"]
            != ("pending_conflict" if edit.id == rule_id else "active")
            for edit in edits
        ):
            raise ValueError("conflict changed; reload it before saving")
        current_conflicts = _find_conflicting_active_rules(
            database,
            rule_id=rule_id,
            preferred_value=str(by_id[rule_id]["preferred_value"]),
            avoid_values=json.loads(str(by_id[rule_id]["avoid_values_json"])),
        )
        if {conflict_id for conflict_id, _ in current_conflicts} != set(ids[1:]):
            raise ValueError("conflict changed; reload it before saving")
        if database.execute(
            "SELECT 1 FROM learned_rules WHERE canonical_key IN "
            f"({','.join('?' for _ in final_keys)}) "
            f"AND id NOT IN ({','.join('?' for _ in ids)})",
            (*final_keys, *ids),
        ).fetchone():
            raise ValueError("another learned rule already uses this value")

        changed: set[int] = set()
        for edit in edits:
            row = by_id[edit.id]
            stored_triggers = tuple(
                str(item["keyword"])
                for item in database.execute(
                    "SELECT keyword FROM rule_keywords WHERE rule_id = ? "
                    "ORDER BY rowid",
                    (edit.id,),
                )
            )
            if (
                str(row["preferred_value"]) != prepared[edit.id][1]
                or tuple(json.loads(str(row["avoid_values_json"])))
                != prepared[edit.id][2]
                or stored_triggers != prepared[edit.id][5]
            ):
                changed.add(edit.id)

        # Free all old keys first, allowing two edited rules to exchange targets.
        database.executemany(
            "UPDATE learned_rules SET canonical_key = ? WHERE id = ?",
            [
                (f"conflict-edit:{edit.id}:{uuid.uuid4().hex}", edit.id)
                for edit in edits
                if str(by_id[edit.id]["canonical_key"]) != prepared[edit.id][4]
            ],
        )
        for edit in edits:
            if edit.id not in changed and edit.id != rule_id:
                continue
            _, preferred, avoid, _, key, triggers = prepared[edit.id]
            database.execute(
                "UPDATE learned_rules SET canonical_key = ?, preferred_value = ?, "
                "avoid_values_json = ?, status = 'active', "
                "manual_override = CASE WHEN ? THEN 1 ELSE manual_override END, "
                "user_reviewed = 1, updated_at = ? WHERE id = ?",
                (
                    key,
                    preferred,
                    json.dumps(avoid, ensure_ascii=False),
                    int(edit.id in changed),
                    now,
                    edit.id,
                ),
            )
            if edit.id in changed:
                database.execute(
                    "DELETE FROM rule_keywords WHERE rule_id = ?", (edit.id,)
                )
                database.executemany(
                    "INSERT INTO rule_keywords(rule_id, keyword, normalized_keyword, weight) "
                    "VALUES(?, ?, ?, 1)",
                    [
                        (edit.id, value, normalize_match_text(value))
                        for value in triggers
                    ],
                )
        if any(
            _find_conflicting_active_rules(
                database,
                rule_id=edit.id,
                preferred_value=prepared[edit.id][1],
                avoid_values=prepared[edit.id][2],
            )
            for edit in edits
        ):
            raise ValueError("edited rules still conflict")

        for row in rows:
            old_key = str(row["canonical_key"])
            if old_key not in final_keys:
                database.execute(
                    "INSERT OR IGNORE INTO rule_suppressions(canonical_key, created_at) "
                    "VALUES(?, ?)",
                    (old_key, now),
                )
        for edit in edits:
            preferred = prepared[edit.id][1]
            database.executemany(
                "DELETE FROM rule_suppressions WHERE canonical_key = ?",
                [
                    (key,)
                    for key in (
                        prepared[edit.id][4],
                        *_legacy_canonical_keys(preferred),
                    )
                ],
            )
        _recheck_pending_conflicts(database, now)
        database.commit()


def _describe_rule_conflict(
    new_preferred: str,
    new_avoid: Sequence[str],
    old_preferred: str,
    old_avoid: Sequence[str],
) -> list[str]:
    reasons: list[str] = []

    def normalization_note(preferred: str, avoided: str) -> str:
        return (
            "（按统一大小写、标点和空白后的内容匹配）" if preferred != avoided else ""
        )

    for value in old_avoid:
        if normalize_match_text(new_preferred) == normalize_match_text(value):
            reasons.append(
                f"新规则首选“{new_preferred}”，"
                f"但当前规则“{old_preferred}”将“{value}”列为避免内容"
                f"{normalization_note(new_preferred, value)}。"
            )
    for value in new_avoid:
        if normalize_match_text(old_preferred) == normalize_match_text(value):
            reasons.append(
                f"当前规则首选“{old_preferred}”，"
                f"但新规则“{new_preferred}”将“{value}”列为避免内容"
                f"{normalization_note(old_preferred, value)}。"
            )
    return list(dict.fromkeys(reasons))


def get_pending_rule_conflicts() -> list[dict[str, object]]:
    """Return pending rules and the active rules they directly reverse."""
    with state_db.connection() as database:
        pending = database.execute(
            "SELECT id, preferred_value, avoid_values_json, updated_at "
            "FROM learned_rules WHERE status = 'pending_conflict' "
            "ORDER BY created_at, id"
        ).fetchall()
        results: list[dict[str, object]] = []
        for row in pending:
            avoid = json.loads(str(row["avoid_values_json"]))
            conflicts = _find_conflicting_active_rules(
                database,
                rule_id=int(row["id"]),
                preferred_value=str(row["preferred_value"]),
                avoid_values=avoid,
            )
            if not conflicts:
                continue
            active = database.execute(
                "SELECT id, preferred_value, avoid_values_json, updated_at "
                "FROM learned_rules "
                f"WHERE id IN ({','.join('?' for _ in conflicts)})",
                tuple(conflict_id for conflict_id, _ in conflicts),
            ).fetchall()
            results.append(
                {
                    "reasons": [
                        reason
                        for item in active
                        for reason in _describe_rule_conflict(
                            str(row["preferred_value"]),
                            avoid,
                            str(item["preferred_value"]),
                            json.loads(str(item["avoid_values_json"])),
                        )
                    ],
                    "new_rule": {
                        "id": int(row["id"]),
                        "preferred_value": str(row["preferred_value"]),
                        "avoid_values": json.loads(str(row["avoid_values_json"])),
                        "updated_at": float(row["updated_at"]),
                        "keywords": [
                            str(item["keyword"])
                            for item in database.execute(
                                "SELECT keyword FROM rule_keywords WHERE rule_id = ? "
                                "ORDER BY rowid",
                                (int(row["id"]),),
                            )
                        ],
                    },
                    "old_rules": [
                        {
                            "id": int(item["id"]),
                            "preferred_value": str(item["preferred_value"]),
                            "avoid_values": json.loads(str(item["avoid_values_json"])),
                            "updated_at": float(item["updated_at"]),
                            "keywords": [
                                str(keyword["keyword"])
                                for keyword in database.execute(
                                    "SELECT keyword FROM rule_keywords WHERE rule_id = ? "
                                    "ORDER BY rowid",
                                    (int(item["id"]),),
                                )
                            ],
                        }
                        for item in active
                    ],
                }
            )
    return results


def clear_personalization_data() -> dict[str, int]:
    """Clear the correction journal, learned rules, and reflection audit runs."""
    with state_db.connection() as database:
        database.execute("BEGIN IMMEDIATE")
        counts = {
            "corrections": int(
                database.execute("SELECT COUNT(*) FROM correction_events").fetchone()[0]
            ),
            "rules": int(
                database.execute("SELECT COUNT(*) FROM learned_rules").fetchone()[0]
            ),
            "reflection_runs": int(
                database.execute("SELECT COUNT(*) FROM reflection_runs").fetchone()[0]
            ),
        }
        database.execute("DELETE FROM learned_rules")
        database.execute("DELETE FROM rule_suppressions")
        database.execute("DELETE FROM correction_events")
        database.execute("DELETE FROM reflection_runs")
        database.commit()
    return counts


def _validated_values(
    values: Sequence[str], *, max_items: int, max_chars: int
) -> tuple[str, ...]:
    cleaned: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("rule values must be strings")
        if not value.strip():
            raise ValueError("rule value has an invalid length")
        for part in re.split(r"[\r\n]+", value):
            item = part.strip()
            if not item:
                continue
            if len(item) > max_chars:
                raise ValueError("rule value has an invalid length")
            cleaned.append(item)
    if len(cleaned) > max_items:
        raise ValueError("too many rule values")
    return _dedupe_values(cleaned)
