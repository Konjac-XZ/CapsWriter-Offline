import sqlite3
from pathlib import Path
from typing import cast

import pytest

from src.infra import state_db
from src.personalization.store import (
    PreferenceProposal,
    ReflectionOutcome,
    _canonical_key,
    apply_reflection_outcomes,
    clear_personalization_data,
    create_learned_preference,
    delete_learned_preference,
    get_learned_preferences_snapshot,
    get_reflection_store_snapshot,
    lease_due_corrections,
    mark_correction_failure,
    record_correction,
    record_preference_usage,
    search_preferences,
    set_learned_preference_reviewed,
    update_learned_preference,
)


@pytest.fixture(autouse=True)
def isolate_state_database(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")


def _proposal(*, kind: str = "terminology") -> PreferenceProposal:
    return PreferenceProposal(
        kind=kind,
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("TypeScript", "Type Script", "前端"),
    )


def _reflect_preference(
    session_id: str, proposal: PreferenceProposal, observed_at: float
) -> int:
    assert record_correction(
        session_id=session_id,
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=observed_at,
    )
    event = lease_due_corrections(now=observed_at + 1, settle_seconds=0)[0]
    assert apply_reflection_outcomes(
        [event],
        [ReflectionOutcome(event.id, event.event_revision, "preference", proposal)],
        now=observed_at + 2,
    )[:2] == (1, 0)
    return event.id


def test_reflection_store_snapshot_reports_queue_without_text_content():
    assert record_correction(
        session_id="session-status",
        asr_text="sensitive original",
        committed_text="sensitive committed",
        corrected_text="sensitive corrected",
        observed_at=10,
    )

    snapshot = get_reflection_store_snapshot(now=20)

    assert snapshot["corrections"] == {
        "total": 1,
        "pending": 1,
        "due": 1,
        "leased": 0,
    }
    assert "sensitive" not in repr(snapshot)


def test_due_count_uses_same_settle_cutoff_as_worker():
    assert record_correction(
        session_id="session-settling",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=10,
    )

    settling = get_reflection_store_snapshot(now=20, settle_seconds=15)
    settled = get_reflection_store_snapshot(now=25, settle_seconds=15)

    settling_counts = cast(dict[str, int], settling["corrections"])
    settled_counts = cast(dict[str, int], settled["corrections"])
    assert settling_counts["pending"] == 1
    assert settling_counts["due"] == 0
    assert settled_counts["due"] == 1


def test_learned_preferences_snapshot_returns_displayable_details():
    record_correction(
        session_id="session-preference-list",
        asr_text="private raw text",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=10,
    )
    events = lease_due_corrections(now=20, settle_seconds=0)
    outcome = ReflectionOutcome(
        event_id=events[0].id,
        event_revision=events[0].event_revision,
        classification="preference",
        proposal=_proposal(),
    )
    apply_reflection_outcomes(events, [outcome], now=25)

    snapshot = get_learned_preferences_snapshot()

    assert snapshot["total"] == 1
    item = cast(list[dict[str, object]], snapshot["items"])[0]
    assert item["preferred_value"] == "TypeScript"
    assert item["avoid_values"] == ["Type Script"]
    assert item["status"] == "active"
    assert item["user_reviewed"] is False
    assert item["evidence_count"] == 1
    assert item["keywords"] == ["Type Script"]
    assert "private raw text" not in repr(snapshot)


def test_reflection_stores_multiple_preferences_from_one_correction():
    assert record_correction(
        session_id="session-multiple",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=10,
    )
    event = lease_due_corrections(now=20, settle_seconds=0)[0]
    outcomes = [
        ReflectionOutcome(event.id, event.event_revision, "preference", proposal)
        for proposal in (
            _proposal(),
            PreferenceProposal("style", "简短表达", (), ("技术文档",)),
        )
    ]

    assert apply_reflection_outcomes([event], outcomes, now=25) == (1, 0, 2)
    items = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])
    assert {item["preferred_value"] for item in items} == {
        "TypeScript",
        "简短表达",
    }
    assert all(item["evidence_count"] == 1 for item in items)


def test_learned_preferences_snapshot_pages_filters_and_sorts():
    ids = [
        create_learned_preference(
            kind="terminology",
            preferred_value=value,
            avoid_values=(),
            keywords=(value,),
            status=status,
        )
        for value, status in (
            ("Zulu", "active"),
            ("alpha", "candidate"),
            ("Bravo", "active"),
        )
    ]
    with state_db.connection() as database:
        database.execute(
            "UPDATE learned_preferences SET match_count = ?, updated_at = ? WHERE id = ?",
            (2, 20, ids[0]),
        )
        database.execute(
            "UPDATE learned_preferences SET match_count = ?, updated_at = ? WHERE id = ?",
            (9, 10, ids[1]),
        )
        database.execute(
            "UPDATE learned_preferences SET match_count = ?, updated_at = ? WHERE id = ?",
            (5, 30, ids[2]),
        )
        database.commit()

    first_page = get_learned_preferences_snapshot(limit=2, sort="usage_desc")
    second_page = get_learned_preferences_snapshot(
        limit=2,
        offset=2,
        sort="usage_desc",
    )
    active_by_name = get_learned_preferences_snapshot(
        status="active",
        sort="preferred_asc",
    )
    by_update = get_learned_preferences_snapshot(sort="updated_desc")

    assert first_page["total"] == 3
    assert first_page["filtered_total"] == 3
    assert [
        item["preferred_value"]
        for item in cast(list[dict[str, object]], first_page["items"])
    ] == ["alpha", "Bravo"]
    assert [
        item["preferred_value"]
        for item in cast(list[dict[str, object]], second_page["items"])
    ] == ["Zulu"]
    assert active_by_name["total"] == 3
    assert active_by_name["filtered_total"] == 2
    assert [
        item["preferred_value"]
        for item in cast(list[dict[str, object]], active_by_name["items"])
    ] == ["Bravo", "Zulu"]
    assert [
        item["preferred_value"]
        for item in cast(list[dict[str, object]], by_update["items"])
    ] == ["Bravo", "Zulu", "alpha"]


@pytest.mark.parametrize(
    "field,value", [("status", "unknown"), ("review", "unknown"), ("sort", "unknown")]
)
def test_learned_preferences_snapshot_rejects_unknown_query_options(field, value):
    with pytest.raises(ValueError, match=f"unsupported preference {field}"):
        get_learned_preferences_snapshot(**{field: value})


def test_review_status_filters_and_preserves_matching_and_edits():
    _reflect_preference("review-auto", _proposal(), 10)
    automatic = cast(
        list[dict[str, object]], get_learned_preferences_snapshot()["items"]
    )[0]
    automatic_id = int(cast(int, automatic["id"]))
    manual_id = create_learned_preference(
        kind="terminology",
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )

    assert automatic["user_reviewed"] is False
    assert get_learned_preferences_snapshot(review="unreviewed")["filtered_total"] == 1
    assert get_learned_preferences_snapshot(review="reviewed")["filtered_total"] == 1
    assert search_preferences("Type Script")[0].id == automatic_id

    set_learned_preference_reviewed(automatic_id, True)
    assert get_learned_preferences_snapshot(review="reviewed")["filtered_total"] == 2
    second_reviewed_page = get_learned_preferences_snapshot(
        review="reviewed", limit=1, offset=1
    )
    assert len(cast(list[dict[str, object]], second_reviewed_page["items"])) == 1
    _reflect_preference("review-auto-again", _proposal(), 20)
    automatic_after = cast(
        list[dict[str, object]],
        get_learned_preferences_snapshot(query="TypeScript")["items"],
    )[0]
    assert automatic_after["user_reviewed"] is True

    set_learned_preference_reviewed(manual_id, False)
    update_learned_preference(
        preference_id=manual_id,
        kind="terminology",
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )
    assert get_learned_preferences_snapshot(review="unreviewed")["filtered_total"] == 1
    assert search_preferences("Caps Writer")[0].id == manual_id
    with pytest.raises(ValueError, match="does not exist"):
        set_learned_preference_reviewed(999999, True)
    with pytest.raises(ValueError, match="boolean"):
        set_learned_preference_reviewed(manual_id, cast(bool, 1))


@pytest.mark.parametrize(
    ("initial", "incoming"),
    [
        (
            _proposal(),
            PreferenceProposal(
                "terminology", "TypeScript", ("Type Script", "Type Scripted"), ()
            ),
        ),
        (
            PreferenceProposal("style", "简短表达", (), ("技术文档",)),
            PreferenceProposal("style", "简短表达", (), ("技术文档", "开发文档")),
        ),
    ],
)
def test_reflection_new_terms_reset_reviewed_flag(initial, incoming):
    _reflect_preference("initial", initial, 10)
    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    preference_id = int(cast(int, item["id"]))
    set_learned_preference_reviewed(preference_id, True)

    _reflect_preference("repeat", incoming, 20)

    updated = cast(
        list[dict[str, object]], get_learned_preferences_snapshot()["items"]
    )[0]
    assert updated["user_reviewed"] is False


@pytest.mark.parametrize(
    ("avoid_values", "keywords"),
    [
        (("Caps Writer", "Caps  Writer app"), ("Caps Writer",)),
        (("Caps Writer",), ("Caps Writer", "语音输入法")),
    ],
)
def test_manual_new_terms_reset_reviewed_flag(avoid_values, keywords):
    preference_id = create_learned_preference(
        kind="terminology",
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )

    update_learned_preference(
        preference_id=preference_id,
        kind="terminology",
        preferred_value="CapsWriter",
        avoid_values=avoid_values,
        keywords=keywords,
        status="active",
    )

    updated = cast(
        list[dict[str, object]], get_learned_preferences_snapshot()["items"]
    )[0]
    assert updated["user_reviewed"] is False


def test_reflection_merges_new_kind_into_original_preference():
    _reflect_preference("first-kind", _proposal(kind="terminology"), 10)
    original = cast(
        list[dict[str, object]], get_learned_preferences_snapshot()["items"]
    )[0]
    original_id = int(cast(int, original["id"]))
    incoming = PreferenceProposal(
        kind="spelling",
        preferred_value="TypeScript",
        avoid_values=("TypeS cript",),
        keywords=("TypeS cript",),
    )
    with state_db.connection() as database:
        database.execute(
            "INSERT INTO preference_suppressions(canonical_key, created_at) "
            "VALUES(?, ?)",
            (_canonical_key(incoming), 15),
        )
        database.commit()

    _reflect_preference("second-kind", incoming, 20)
    _reflect_preference("third-kind", _proposal(kind="casing"), 30)

    items = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["id"] == original_id
    assert items[0]["kind"] == "terminology"
    assert items[0]["avoid_values"] == ["Type Script", "TypeS cript"]
    assert items[0]["evidence_count"] == 3
    assert items[0]["user_reviewed"] is False
    assert search_preferences("TypeS cript")[0].id == original_id


def test_reflection_does_not_duplicate_manually_managed_original_kind():
    original_id = create_learned_preference(
        kind="terminology",
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("Type Script",),
        status="active",
    )

    _reflect_preference("manual-original", _proposal(kind="spelling"), 10)

    items = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["id"] == original_id
    assert items[0]["kind"] == "terminology"
    assert items[0]["evidence_count"] == 0


def test_learned_preferences_snapshot_searches_visible_preference_fields():
    create_learned_preference(
        kind="terminology",
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("前端项目",),
        status="active",
    )
    create_learned_preference(
        kind="style",
        preferred_value="使用简短句子",
        avoid_values=("冗长表达",),
        keywords=("行政报告",),
        status="candidate",
    )

    by_preferred = get_learned_preferences_snapshot(query="typescript")
    by_avoid = get_learned_preferences_snapshot(query="冗长")
    by_keyword = get_learned_preferences_snapshot(query="行政报告")
    active_keyword = get_learned_preferences_snapshot(
        query="行政报告",
        status="active",
    )
    literal_wildcard = get_learned_preferences_snapshot(query="%")

    assert by_preferred["filtered_total"] == 1
    assert by_avoid["filtered_total"] == 1
    assert by_keyword["filtered_total"] == 1
    assert active_keyword["filtered_total"] == 0
    assert literal_wildcard["filtered_total"] == 0


def test_manual_preference_can_be_created_and_retrieved():
    preference_id = create_learned_preference(
        kind="terminology",
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )

    snapshot = get_learned_preferences_snapshot()
    item = cast(list[dict[str, object]], snapshot["items"])[0]
    assert item["id"] == preference_id
    assert item["preferred_value"] == "CapsWriter"
    assert item["evidence_count"] == 0
    assert item["keywords"] == ["Caps Writer"]

    with pytest.raises(ValueError, match="already uses this value"):
        create_learned_preference(
            kind="terminology",
            preferred_value="CapsWriter",
            avoid_values=("Caps Writer",),
            keywords=(),
            status="active",
        )


def test_manual_formatting_preference_preserves_explicit_retrieval_triggers():
    preference_id = create_learned_preference(
        kind="formatting",
        preferred_value="使用全角空格包裹反引号代码块",
        avoid_values=("`data`", "`src`"),
        keywords=("JSON 文件", "子目录", "目录"),
        status="active",
    )

    update_learned_preference(
        preference_id=preference_id,
        kind="formatting",
        preferred_value="使用全角空格包裹反引号代码块",
        avoid_values=("`data`", "`src`"),
        keywords=("JSON 文件", "子目录", "目录"),
        status="active",
    )

    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    assert item["avoid_values"] == ["`data`", "`src`"]
    assert item["keywords"] == ["JSON 文件", "子目录", "目录"]
    assert search_preferences("JSON 文件")
    assert search_preferences("`data`") == []


def test_manual_exact_preference_uses_avoid_values_when_keywords_are_empty():
    create_learned_preference(
        kind="terminology",
        preferred_value="dnsmasq",
        avoid_values=("DNS mask", "DNSMask"),
        keywords=(),
        status="active",
    )

    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    assert item["keywords"] == ["DNS mask", "DNSMask"]


def test_exact_preference_retrieval_accepts_separator_and_typo_variants():
    create_learned_preference(
        kind="terminology",
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=(),
        status="active",
    )

    separator_match = search_preferences(
        "项目使用 Type-Script 编写", fuzzy_enabled=False
    )
    typo_match = search_preferences("项目使用 Type Scrip 编写")

    assert [item.preferred_value for item in separator_match] == ["TypeScript"]
    assert [item.preferred_value for item in typo_match] == ["TypeScript"]
    assert search_preferences("项目使用 Type Scrip 编写", fuzzy_enabled=False) == []


def test_short_ascii_trigger_remains_boundary_exact():
    create_learned_preference(
        kind="casing",
        preferred_value="C",
        avoid_values=("c",),
        keywords=(),
        status="active",
    )

    assert search_preferences("请运行 cat 命令") == []
    assert search_preferences("请使用 c 编写")


def test_long_chinese_terminology_can_match_homophone_asr_variant():
    create_learned_preference(
        kind="terminology",
        preferred_value="贝叶斯网络",
        avoid_values=("倍业思网络",),
        keywords=(),
        status="active",
    )

    matches = search_preferences("这里使用背夜思网络进行推断")

    assert [item.preferred_value for item in matches] == ["贝叶斯网络"]
    assert search_preferences("这里使用背夜思网络进行推断", pinyin_enabled=False) == []


def test_broad_preference_does_not_fuzzy_match_short_chinese_trigger():
    create_learned_preference(
        kind="formatting",
        preferred_value="使用技术文档格式",
        avoid_values=(),
        keywords=("技术文挡",),
        status="active",
    )

    assert search_preferences("请整理这份技术文档") == []


def test_manual_preference_splits_embedded_line_breaks():
    create_learned_preference(
        kind="formatting",
        preferred_value="使用上下文格式",
        avoid_values=("旧格式一\r旧格式二\n旧格式三",),
        keywords=("上下文一\r\n上下文二",),
        status="active",
    )

    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    assert item["avoid_values"] == ["旧格式一", "旧格式二", "旧格式三"]
    assert item["keywords"] == ["上下文一", "上下文二"]


def test_correction_is_durable_and_multiple_edits_coalesce():
    assert record_correction(
        session_id="session-1",
        asr_text="Type Script",
        polish_history_context=["更早上屏", "最近上屏"],
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=10,
    )
    assert record_correction(
        session_id="session-1",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript 代码",
        observed_at=20,
    )

    events = lease_due_corrections(
        now=30,
        settle_seconds=0,
        batch_size=5,
        lease_seconds=60,
    )

    assert len(events) == 1
    assert events[0].event_revision == 2
    assert events[0].corrected_text == "TypeScript 代码"
    assert events[0].polish_history_context == ("更早上屏", "最近上屏")
    with state_db.connection() as database:
        assert (
            database.execute("SELECT COUNT(*) FROM correction_events").fetchone()[0]
            == 1
        )


def test_reverting_to_committed_text_acknowledges_latest_revision():
    record_correction(
        session_id="session-1",
        asr_text="原文",
        committed_text="原文",
        corrected_text="修改",
        observed_at=10,
    )
    record_correction(
        session_id="session-1",
        asr_text="原文",
        committed_text="原文",
        corrected_text="原文",
        observed_at=20,
    )

    assert lease_due_corrections(now=30, settle_seconds=0) == []
    with state_db.connection() as database:
        row = database.execute(
            "SELECT event_revision, processed_revision FROM correction_events"
        ).fetchone()
    assert tuple(row) == (2, 2)


def test_reverting_learned_correction_retracts_its_preference():
    event_id = _reflect_preference("session-reverted", _proposal(), 10)
    assert search_preferences("Type Script")

    assert record_correction(
        session_id="session-reverted",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="Type Script",
        observed_at=20,
    )

    assert search_preferences("Type Script") == []
    assert lease_due_corrections(now=21, settle_seconds=0) == []
    with state_db.connection() as database:
        assert (
            database.execute("SELECT COUNT(*) FROM preference_evidence").fetchone()[0]
            == 0
        )
        assert (
            database.execute("SELECT COUNT(*) FROM learned_preferences").fetchone()[0]
            == 0
        )
        row = database.execute(
            "SELECT event_revision, processed_revision FROM correction_events WHERE id = ?",
            (event_id,),
        ).fetchone()
    assert tuple(row) == (2, 2)


def test_revising_one_of_two_corrections_reduces_preference_evidence():
    _reflect_preference("session-first", _proposal(kind="style"), 10)
    _reflect_preference("session-second", _proposal(kind="style"), 20)
    assert search_preferences("Type Script")

    assert record_correction(
        session_id="session-first",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="Type Script",
        observed_at=30,
    )

    with state_db.connection() as database:
        row = database.execute(
            "SELECT evidence_count, status FROM learned_preferences"
        ).fetchone()
    assert tuple(row) == (1, "candidate")
    assert search_preferences("Type Script") == []


def test_reverting_winning_correction_restores_still_supported_rule():
    _reflect_preference("session-original", _proposal(), 10)
    opposite = PreferenceProposal(
        kind="terminology",
        preferred_value="Type Script",
        avoid_values=("TypeScript",),
        keywords=("TypeScript",),
    )
    _reflect_preference("session-opposite-1", opposite, 20)
    _reflect_preference("session-opposite-2", opposite, 30)

    for session_id in ("session-opposite-1", "session-opposite-2"):
        assert record_correction(
            session_id=session_id,
            asr_text="Type Script",
            committed_text="Type Script",
            corrected_text="Type Script",
            observed_at=40,
        )

    with state_db.connection() as database:
        rows = database.execute(
            "SELECT preferred_value, status FROM learned_preferences"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("TypeScript", "active")]


def test_reflection_upsert_activates_and_retrieves_scoped_preference():
    record_correction(
        session_id="session-1",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=10,
    )
    events = lease_due_corrections(now=20, settle_seconds=0)
    outcome = ReflectionOutcome(
        event_id=events[0].id,
        event_revision=events[0].event_revision,
        classification="preference",
        proposal=_proposal(),
    )

    assert apply_reflection_outcomes(events, [outcome], now=25) == (1, 0, 1)
    matches = search_preferences("我们用 Type Script 开发前端")

    assert len(matches) == 1
    assert matches[0].preferred_value == "TypeScript"
    assert "Type Script" in matches[0].matched_keywords
    with state_db.connection() as database:
        row = database.execute(
            "SELECT processed_revision, event_revision FROM correction_events"
        ).fetchone()
        preference = database.execute(
            "SELECT status, evidence_count, match_count FROM learned_preferences"
        ).fetchone()
    assert tuple(row) == (1, 1)
    assert tuple(preference) == ("active", 1, 0)
    record_preference_usage([matches[0].id, matches[0].id], now=30)
    with state_db.connection() as database:
        usage = database.execute(
            "SELECT match_count, last_matched_at FROM learned_preferences"
        ).fetchone()
    assert tuple(usage) == (1, 30.0)


def test_broad_style_preference_requires_two_distinct_evidence_events():
    for index in (1, 2):
        record_correction(
            session_id=f"session-{index}",
            asr_text="原文",
            committed_text=f"较长表达 {index}",
            corrected_text=f"简洁表达 {index}",
            observed_at=float(index),
        )
    first, second = lease_due_corrections(
        now=10,
        settle_seconds=0,
        batch_size=2,
    )
    style = PreferenceProposal(
        kind="style",
        preferred_value="使用简洁表达",
        avoid_values=(),
        keywords=("表达", "说明"),
    )

    apply_reflection_outcomes(
        [first],
        [
            ReflectionOutcome(
                first.id,
                first.event_revision,
                "preference",
                style,
            )
        ],
        now=11,
    )
    assert search_preferences("请说明这个表达") == []

    apply_reflection_outcomes(
        [second],
        [
            ReflectionOutcome(
                second.id,
                second.event_revision,
                "preference",
                style,
            )
        ],
        now=13,
    )
    assert len(search_preferences("请说明这个表达")) == 1


def test_conflicting_preference_stays_candidate_until_repeated_then_supersedes():
    proposals = (
        PreferenceProposal(
            "terminology",
            "TypeScript",
            ("TSF",),
            ("TypeScript", "TSF"),
        ),
        PreferenceProposal(
            "terminology",
            "TSF",
            ("TypeScript",),
            ("TypeScript", "TSF"),
        ),
    )

    def reflect(session: str, proposal: PreferenceProposal, observed_at: float) -> None:
        record_correction(
            session_id=session,
            asr_text="术语",
            committed_text=f"请使用 {proposal.avoid_values[0]}",
            corrected_text=f"请使用 {proposal.preferred_value}",
            observed_at=observed_at,
        )
        event = lease_due_corrections(
            now=observed_at + 1,
            settle_seconds=0,
            batch_size=1,
        )[0]
        apply_reflection_outcomes(
            [event],
            [
                ReflectionOutcome(
                    event.id,
                    event.event_revision,
                    "preference",
                    proposal,
                )
            ],
            now=observed_at + 2,
        )

    reflect("session-1", proposals[0], 1)
    reflect("session-2", proposals[1], 10)
    assert [item.preferred_value for item in search_preferences("TypeScript TSF")] == [
        "TypeScript"
    ]

    reflect("session-3", proposals[1], 20)
    assert [item.preferred_value for item in search_preferences("TypeScript TSF")] == [
        "TSF"
    ]
    with state_db.connection() as database:
        statuses = {
            row["preferred_value"]: row["status"]
            for row in database.execute(
                "SELECT preferred_value, status FROM learned_preferences"
            )
        }
    assert statuses == {"TypeScript": "superseded", "TSF": "active"}


def test_changed_event_revision_cannot_acknowledge_or_store_stale_result():
    record_correction(
        session_id="session-1",
        asr_text="原文",
        committed_text="原文",
        corrected_text="第一次修改",
        observed_at=10,
    )
    events = lease_due_corrections(now=20, settle_seconds=0)
    record_correction(
        session_id="session-1",
        asr_text="原文",
        committed_text="原文",
        corrected_text="第二次修改",
        observed_at=21,
    )
    outcome = ReflectionOutcome(
        events[0].id,
        events[0].event_revision,
        "preference",
        _proposal(),
    )

    assert apply_reflection_outcomes(events, [outcome], now=22) == (0, 1, 0)
    with state_db.connection() as database:
        assert (
            database.execute("SELECT COUNT(*) FROM learned_preferences").fetchone()[0]
            == 0
        )
        row = database.execute(
            "SELECT event_revision, processed_revision FROM correction_events"
        ).fetchone()
    assert tuple(row) == (2, 0)


def test_failed_reflection_uses_retry_backoff():
    record_correction(
        session_id="session-1",
        asr_text="原文",
        committed_text="原文",
        corrected_text="修改",
        observed_at=10,
    )
    events = lease_due_corrections(now=20, settle_seconds=0)

    mark_correction_failure(
        events,
        "ValueError",
        error_detail="reflection response must contain a results array",
        now=20,
        base_delay_seconds=10,
        max_delay_seconds=60,
    )

    assert lease_due_corrections(now=29, settle_seconds=0) == []
    retried = lease_due_corrections(now=30, settle_seconds=0)
    assert len(retried) == 1
    assert retried[0].last_error == (
        "ValueError: reflection response must contain a results array"
    )


def test_manual_reflection_can_bypass_retry_backoff():
    record_correction(
        session_id="session-1",
        asr_text="原文",
        committed_text="原文",
        corrected_text="修改",
        observed_at=10,
    )
    events = lease_due_corrections(now=20, settle_seconds=0)
    mark_correction_failure(
        events,
        "ValueError",
        now=20,
        base_delay_seconds=60,
        max_delay_seconds=60,
    )

    assert lease_due_corrections(now=21, settle_seconds=0) == []
    forced = lease_due_corrections(
        now=21,
        settle_seconds=0,
        ignore_retry_delay=True,
    )

    assert len(forced) == 1
    assert forced[0].attempt_count == 1


def test_schema_upgrade_adds_asr_column_to_existing_history(
    tmp_path: Path, monkeypatch
):
    path = tmp_path / "legacy.db"
    database = sqlite3.connect(path)
    database.execute(
        "CREATE TABLE finalized_history("
        "sequence INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        "original_text TEXT NOT NULL, current_text TEXT NOT NULL, "
        "tracking_status TEXT NOT NULL, committed_at REAL NOT NULL, "
        "modified_at REAL)"
    )
    database.commit()
    database.close()
    monkeypatch.setattr(state_db, "database_path", lambda: path)

    with state_db.connection() as upgraded:
        columns = {
            row["name"]
            for row in upgraded.execute("PRAGMA table_info(finalized_history)")
        }

    assert "asr_text" in columns


def test_empty_and_unrelated_tracked_text_do_not_enter_reflection_queue():
    assert not record_correction(
        session_id="empty",
        asr_text="原文",
        committed_text="已经上屏的完整语音文本",
        corrected_text="   ",
        observed_at=1,
    )
    assert record_correction(
        session_id="focus-moved",
        asr_text="原文",
        committed_text="这是一段已经上屏、稍后应该保持关联的完整语音输入。",
        corrected_text="修！",
        observed_at=2,
    )

    assert lease_due_corrections(now=10, settle_seconds=0) == []
    with state_db.connection() as database:
        rows = database.execute(
            "SELECT session_id, event_revision, processed_revision FROM correction_events"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("focus-moved", 1, 1)]


def test_preference_crud_and_full_personalization_clear():
    record_correction(
        session_id="session-crud",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=1,
    )
    event = lease_due_corrections(now=2, settle_seconds=0)[0]
    apply_reflection_outcomes(
        [event],
        [
            ReflectionOutcome(
                event.id,
                event.event_revision,
                "preference",
                _proposal(),
            )
        ],
        now=3,
    )
    items = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])
    preference_id = int(cast(int, items[0]["id"]))

    update_learned_preference(
        preference_id=preference_id,
        kind="terminology",
        preferred_value="TypeScript SDK",
        avoid_values=("Type Script SDK",),
        keywords=("Type Script SDK",),
        status="candidate",
    )
    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    assert item["preferred_value"] == "TypeScript SDK"
    assert item["status"] == "candidate"
    assert item["keywords"] == ["Type Script SDK"]

    assert delete_learned_preference(preference_id)
    assert not delete_learned_preference(preference_id)
    assert get_learned_preferences_snapshot()["total"] == 0

    counts = clear_personalization_data()
    assert counts == {"corrections": 1, "preferences": 0, "reflection_runs": 0}
    corrections = cast(
        dict[str, int], get_reflection_store_snapshot(now=10)["corrections"]
    )
    assert corrections["total"] == 0


def test_manual_edit_remains_authoritative_after_later_reflection():
    _reflect_preference("session-before-edit", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    preference_id = int(cast(int, item["id"]))
    update_learned_preference(
        preference_id=preference_id,
        kind="terminology",
        preferred_value="TypeScript",
        avoid_values=("TS",),
        keywords=("manual context",),
        status="candidate",
    )

    _reflect_preference("session-after-edit", _proposal(), 20)

    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    assert item["status"] == "candidate"
    assert item["avoid_values"] == ["TS"]
    assert item["keywords"] == ["manual context"]
    assert item["evidence_count"] == 1


def test_reverting_evidence_preserves_manually_edited_rule():
    _reflect_preference("session-manual", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    update_learned_preference(
        preference_id=int(cast(int, item["id"])),
        kind="terminology",
        preferred_value="TypeScript",
        avoid_values=("TS",),
        keywords=("manual context",),
        status="active",
    )

    assert record_correction(
        session_id="session-manual",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="Type Script",
        observed_at=20,
    )

    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    assert item["status"] == "active"
    assert item["avoid_values"] == ["TS"]
    assert item["evidence_count"] == 0


def test_manual_active_rule_wins_over_conflicting_automatic_reflection():
    _reflect_preference("session-original", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    update_learned_preference(
        preference_id=int(cast(int, item["id"])),
        kind="terminology",
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("Type Script",),
        status="active",
    )
    opposite = PreferenceProposal(
        kind="terminology",
        preferred_value="Type Script",
        avoid_values=("TypeScript",),
        keywords=("TypeScript",),
    )

    _reflect_preference("session-opposite-1", opposite, 20)
    _reflect_preference("session-opposite-2", opposite, 30)

    with state_db.connection() as database:
        statuses = {
            str(row["preferred_value"]): str(row["status"])
            for row in database.execute(
                "SELECT preferred_value, status FROM learned_preferences"
            )
        }
    assert statuses == {"TypeScript": "active", "Type Script": "candidate"}


def test_manual_rename_suppresses_old_rule_from_future_reflection():
    _reflect_preference("session-before-rename", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    update_learned_preference(
        preference_id=int(cast(int, item["id"])),
        kind="terminology",
        preferred_value="TypeScript SDK",
        avoid_values=("Type Script SDK",),
        keywords=("Type Script SDK",),
        status="active",
    )

    _reflect_preference("session-after-rename", _proposal(), 20)

    items = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["preferred_value"] == "TypeScript SDK"
    assert items[0]["status"] == "active"


def test_manual_delete_suppresses_relearning_until_explicitly_recreated():
    _reflect_preference("session-before-delete", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])[0]
    assert delete_learned_preference(int(cast(int, item["id"])))

    _reflect_preference("session-after-delete", _proposal(), 20)
    assert get_learned_preferences_snapshot()["total"] == 0

    preference_id = create_learned_preference(
        kind="terminology",
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("Type Script",),
        status="active",
    )
    _reflect_preference("session-after-recreate", _proposal(), 30)
    items = cast(list[dict[str, object]], get_learned_preferences_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["id"] == preference_id
    assert items[0]["evidence_count"] == 0

    clear_personalization_data()
    _reflect_preference("session-after-clear", _proposal(), 40)
    assert get_learned_preferences_snapshot()["total"] == 1
