import sqlite3
from pathlib import Path
from typing import cast

import pytest

from src.infra import state_db
from src.personalization.store import (
    RuleConflictEdit,
    RuleProposal,
    ReflectionOutcome,
    _describe_rule_conflict,
    apply_reflection_outcomes,
    clear_personalization_data,
    create_learned_rule,
    delete_learned_rule,
    discard_pending_corrections,
    get_learned_rules_snapshot,
    get_pending_rule_conflicts,
    get_reflection_store_snapshot,
    lease_due_corrections,
    mark_correction_failure,
    record_correction,
    record_rule_usage,
    resolve_rule_conflict,
    save_rule_conflict_edits,
    search_rules,
    set_learned_rule_enabled,
    set_learned_rule_reviewed,
    update_learned_rule,
)


@pytest.fixture(autouse=True)
def isolate_state_database(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")


def _proposal() -> RuleProposal:
    return RuleProposal(
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("TypeScript", "Type Script", "前端"),
    )


@pytest.mark.parametrize(
    ("new_preferred", "new_avoid", "old_preferred", "old_avoid", "count"),
    [
        ("Fuzzer", ["Father"], "MBFuzzer", ["Fuzzer"], 1),
        ("Alpha", ["Beta"], "Beta", ["typo"], 1),
        ("Alpha", ["Beta"], "Beta", ["Alpha"], 2),
        ("ＦＯＯ", ["other"], "Bar", ["foo"], 1),
        ("Foo  Bar", [], "Other", ["foo bar"], 1),
        ("Foo，Bar", [], "Other", ["foo,bar"], 1),
        ("Alpha", ["shared"], "Beta", ["shared"], 0),
        ("Alpha", ["Beta suffix"], "Beta", ["Alpha suffix"], 0),
        ("Alpha", ["typo"], "Alpha", ["other typo"], 0),
    ],
)
def test_conflict_reasons_cover_both_directions_and_normalization(
    new_preferred, new_avoid, old_preferred, old_avoid, count
):
    reasons = _describe_rule_conflict(
        new_preferred, new_avoid, old_preferred, old_avoid
    )
    assert len(reasons) == count
    for reason in reasons:
        assert new_preferred in reason
        assert old_preferred in reason


def test_conflict_response_explains_every_opposing_rule():
    for preferred in ("Alpha", "Beta"):
        create_learned_rule(
            preferred_value=preferred,
            avoid_values=["Gamma"],
            keywords=["shared trigger"],
            status="active",
        )
    create_learned_rule(
        preferred_value="Gamma",
        avoid_values=["Alpha", "Beta"],
        keywords=["different trigger"],
        status="active",
    )
    conflict = get_pending_rule_conflicts()[0]
    reasons = cast(list[str], conflict["reasons"])
    assert len(reasons) == 4
    assert len(cast(list, conflict["old_rules"])) == 2
    assert any("当前规则首选“Alpha”" in reason for reason in reasons)
    assert any("当前规则首选“Beta”" in reason for reason in reasons)


def _reflect_rule(session_id: str, proposal: RuleProposal, observed_at: float) -> int:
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
        [ReflectionOutcome(event.id, event.event_revision, "rule", proposal)],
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


def test_learned_rules_snapshot_returns_displayable_details():
    record_correction(
        session_id="session-rule-list",
        asr_text="private raw text",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=10,
    )
    events = lease_due_corrections(now=20, settle_seconds=0)
    outcome = ReflectionOutcome(
        event_id=events[0].id,
        event_revision=events[0].event_revision,
        classification="rule",
        proposal=_proposal(),
    )
    apply_reflection_outcomes(events, [outcome], now=25)

    snapshot = get_learned_rules_snapshot()

    assert snapshot["total"] == 1
    item = cast(list[dict[str, object]], snapshot["items"])[0]
    assert item["preferred_value"] == "TypeScript"
    assert item["avoid_values"] == ["Type Script"]
    assert item["status"] == "active"
    assert item["user_reviewed"] is False
    assert item["evidence_count"] == 1
    assert set(cast(list[str], item["keywords"])) == {
        "Type Script",
        "TypeScript",
        "前端",
    }
    assert "private raw text" not in repr(snapshot)


def test_reflection_stores_multiple_rules_from_one_correction():
    assert record_correction(
        session_id="session-multiple",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=10,
    )
    event = lease_due_corrections(now=20, settle_seconds=0)[0]
    outcomes = [
        ReflectionOutcome(event.id, event.event_revision, "rule", proposal)
        for proposal in (
            _proposal(),
            RuleProposal("简短表达", (), ("技术文档",)),
        )
    ]

    assert apply_reflection_outcomes([event], outcomes, now=25) == (1, 0, 2)
    items = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    assert {item["preferred_value"] for item in items} == {
        "TypeScript",
        "简短表达",
    }
    assert all(item["evidence_count"] == 1 for item in items)


def test_learned_rules_snapshot_pages_filters_and_sorts():
    ids = [
        create_learned_rule(
            preferred_value=value,
            avoid_values=(),
            keywords=(value,),
            status=status,
        )
        for value, status in (
            ("Zulu", "active"),
            ("alpha", "disabled"),
            ("Bravo", "active"),
        )
    ]
    with state_db.connection() as database:
        database.execute(
            "UPDATE learned_rules SET match_count = ?, updated_at = ? WHERE id = ?",
            (2, 20, ids[0]),
        )
        database.execute(
            "UPDATE learned_rules SET match_count = ?, updated_at = ? WHERE id = ?",
            (9, 10, ids[1]),
        )
        database.execute(
            "UPDATE learned_rules SET match_count = ?, updated_at = ? WHERE id = ?",
            (5, 30, ids[2]),
        )
        database.commit()

    first_page = get_learned_rules_snapshot(limit=2, sort="usage_desc")
    second_page = get_learned_rules_snapshot(
        limit=2,
        offset=2,
        sort="usage_desc",
    )
    active_by_name = get_learned_rules_snapshot(
        status="active",
        sort="preferred_asc",
    )
    by_update = get_learned_rules_snapshot(sort="updated_desc")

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
def test_learned_rules_snapshot_rejects_unknown_query_options(field, value):
    with pytest.raises(ValueError, match=f"unsupported rule {field}"):
        get_learned_rules_snapshot(**{field: value})


def test_review_status_filters_and_preserves_matching_and_edits():
    _reflect_rule("review-auto", _proposal(), 10)
    automatic = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    automatic_id = int(cast(int, automatic["id"]))
    manual_id = create_learned_rule(
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )

    assert automatic["user_reviewed"] is False
    assert get_learned_rules_snapshot(review="unreviewed")["filtered_total"] == 1
    assert get_learned_rules_snapshot(review="reviewed")["filtered_total"] == 1
    assert search_rules("Type Script")[0].id == automatic_id

    set_learned_rule_reviewed(automatic_id, True)
    assert get_learned_rules_snapshot(review="reviewed")["filtered_total"] == 2
    second_reviewed_page = get_learned_rules_snapshot(
        review="reviewed", limit=1, offset=1
    )
    assert len(cast(list[dict[str, object]], second_reviewed_page["items"])) == 1
    _reflect_rule("review-auto-again", _proposal(), 20)
    automatic_after = cast(
        list[dict[str, object]],
        get_learned_rules_snapshot(query="TypeScript")["items"],
    )[0]
    assert automatic_after["user_reviewed"] is True

    set_learned_rule_reviewed(manual_id, False)
    update_learned_rule(
        rule_id=manual_id,
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )
    assert get_learned_rules_snapshot(review="unreviewed")["filtered_total"] == 1
    assert search_rules("Caps Writer")[0].id == manual_id
    with pytest.raises(ValueError, match="does not exist"):
        set_learned_rule_reviewed(999999, True)
    with pytest.raises(ValueError, match="invalid rule review"):
        set_learned_rule_reviewed(manual_id, cast(bool, 1))


@pytest.mark.parametrize(
    ("initial", "incoming"),
    [
        (
            _proposal(),
            RuleProposal("TypeScript", ("Type Script", "Type Scripted"), ()),
        ),
        (
            RuleProposal("简短表达", (), ("技术文档",)),
            RuleProposal("简短表达", (), ("技术文档", "开发文档")),
        ),
    ],
)
def test_reflection_new_terms_reset_reviewed_flag(initial, incoming):
    _reflect_rule("initial", initial, 10)
    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    rule_id = int(cast(int, item["id"]))
    set_learned_rule_reviewed(rule_id, True)

    _reflect_rule("repeat", incoming, 20)

    updated = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert updated["user_reviewed"] is False


@pytest.mark.parametrize(
    ("avoid_values", "keywords"),
    [
        (("Caps Writer", "Caps  Writer app"), ("Caps Writer",)),
        (("Caps Writer",), ("Caps Writer", "语音输入法")),
    ],
)
def test_manual_new_terms_reset_reviewed_flag(avoid_values, keywords):
    rule_id = create_learned_rule(
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )

    update_learned_rule(
        rule_id=rule_id,
        preferred_value="CapsWriter",
        avoid_values=avoid_values,
        keywords=keywords,
        status="active",
    )

    updated = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert updated["user_reviewed"] is False


def test_reflection_merges_new_kind_into_original_rule():
    _reflect_rule("first-kind", _proposal(), 10)
    original = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    original_id = int(cast(int, original["id"]))
    incoming = RuleProposal(
        preferred_value="TypeScript",
        avoid_values=("TypeS cript",),
        keywords=("TypeS cript",),
    )
    _reflect_rule("second-kind", incoming, 20)
    _reflect_rule("third-kind", _proposal(), 30)

    items = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["id"] == original_id
    assert items[0]["avoid_values"] == ["Type Script", "TypeS cript"]
    assert items[0]["evidence_count"] == 3
    assert items[0]["user_reviewed"] is False
    assert search_rules("TypeS cript")[0].id == original_id


def test_reflection_does_not_duplicate_manually_managed_original_kind():
    original_id = create_learned_rule(
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("Type Script",),
        status="active",
    )

    _reflect_rule("manual-original", _proposal(), 10)

    items = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["id"] == original_id
    assert items[0]["evidence_count"] == 0


def test_learned_rules_snapshot_searches_visible_rule_fields():
    create_learned_rule(
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("前端项目",),
        status="active",
    )
    create_learned_rule(
        preferred_value="使用简短句子",
        avoid_values=("冗长表达",),
        keywords=("行政报告",),
        status="disabled",
    )

    by_preferred = get_learned_rules_snapshot(query="typescript")
    by_avoid = get_learned_rules_snapshot(query="冗长")
    by_keyword = get_learned_rules_snapshot(query="行政报告")
    active_keyword = get_learned_rules_snapshot(
        query="行政报告",
        status="active",
    )
    literal_wildcard = get_learned_rules_snapshot(query="%")

    assert by_preferred["filtered_total"] == 1
    assert by_avoid["filtered_total"] == 1
    assert by_keyword["filtered_total"] == 1
    assert active_keyword["filtered_total"] == 0
    assert literal_wildcard["filtered_total"] == 0


def test_manual_rule_can_be_created_and_retrieved():
    rule_id = create_learned_rule(
        preferred_value="CapsWriter",
        avoid_values=("Caps Writer",),
        keywords=("Caps Writer",),
        status="active",
    )

    snapshot = get_learned_rules_snapshot()
    item = cast(list[dict[str, object]], snapshot["items"])[0]
    assert item["id"] == rule_id
    assert item["preferred_value"] == "CapsWriter"
    assert item["evidence_count"] == 0
    assert item["keywords"] == ["Caps Writer"]

    with pytest.raises(ValueError, match="already uses this value"):
        create_learned_rule(
            preferred_value="CapsWriter",
            avoid_values=("Caps Writer",),
            keywords=(),
            status="active",
        )


def test_manual_formatting_rule_preserves_explicit_retrieval_triggers():
    rule_id = create_learned_rule(
        preferred_value="使用全角空格包裹反引号代码块",
        avoid_values=("`data`", "`src`"),
        keywords=("JSON 文件", "子目录", "目录"),
        status="active",
    )

    update_learned_rule(
        rule_id=rule_id,
        preferred_value="使用全角空格包裹反引号代码块",
        avoid_values=("`data`", "`src`"),
        keywords=("JSON 文件", "子目录", "目录"),
        status="active",
    )

    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert item["avoid_values"] == ["`data`", "`src`"]
    assert item["keywords"] == ["JSON 文件", "子目录", "目录"]
    assert search_rules("JSON 文件")
    assert search_rules("`data`") == []


def test_manual_exact_rule_uses_avoid_values_when_keywords_are_empty():
    create_learned_rule(
        preferred_value="dnsmasq",
        avoid_values=("DNS mask", "DNSMask"),
        keywords=(),
        status="active",
    )

    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert item["keywords"] == ["DNS mask", "DNSMask"]


def test_exact_rule_retrieval_accepts_separator_and_typo_variants():
    create_learned_rule(
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=(),
        status="active",
    )

    separator_match = search_rules("项目使用 Type-Script 编写", fuzzy_enabled=False)
    typo_match = search_rules("项目使用 Type Scrip 编写")

    assert [item.preferred_value for item in separator_match] == ["TypeScript"]
    assert [item.preferred_value for item in typo_match] == ["TypeScript"]
    assert search_rules("项目使用 Type Scrip 编写", fuzzy_enabled=False) == []


def test_short_ascii_trigger_remains_boundary_exact():
    create_learned_rule(
        preferred_value="C",
        avoid_values=("c",),
        keywords=(),
        status="active",
    )

    assert search_rules("请运行 cat 命令") == []
    assert search_rules("请使用 c 编写")


def test_long_chinese_terminology_can_match_homophone_asr_variant():
    create_learned_rule(
        preferred_value="贝叶斯网络",
        avoid_values=("倍业思网络",),
        keywords=(),
        status="active",
    )

    matches = search_rules("这里使用背夜思网络进行推断")

    assert [item.preferred_value for item in matches] == ["贝叶斯网络"]
    assert search_rules("这里使用背夜思网络进行推断", pinyin_enabled=False) == []


def test_broad_rule_does_not_fuzzy_match_short_chinese_trigger():
    create_learned_rule(
        preferred_value="使用技术文档格式",
        avoid_values=(),
        keywords=("技术文挡",),
        status="active",
    )

    assert search_rules("请整理这份技术文档", pinyin_enabled=False) == []


def test_pinyin_fallback_scans_each_length_once(monkeypatch):
    from src.personalization import store

    calls = []
    original = store.lazy_pinyin

    def count(text, **kwargs):
        calls.append(text)
        return original(text, **kwargs)

    monkeypatch.setattr(store, "lazy_pinyin", count)
    store._keyword_pinyin.cache_clear()
    terms = [f"我来调度{chr(0x4E00 + i)}" for i in range(100)]
    sentence = "我们明天一起出去走走"
    assert store._pinyin_matches(terms, sentence) == set()
    assert set(terms).issubset(calls)
    assert [s for s in calls if len(s) == 5 and s not in terms] == [sentence[:5]]
    calls.clear()
    assert store._pinyin_matches(terms, sentence) == set()
    assert not set(terms).intersection(calls)
    assert [s for s in calls if len(s) == 5] == [sentence[:5]]


def test_pinyin_index_matches_exhaustive_search_with_phrase_prefixes():
    from src.personalization import store

    runs = ["重庆银行重要业务", "行长重新长大", "银行行长重复", "乐队音乐快乐"]
    words = [
        "崇庆银行",
        "银行行长",
        "重庆银行重要业务",
        "快乐音乐",
        "航长重庆",
        "乐队音乐",
    ]
    expected = {
        word
        for word in words
        for run in runs
        for i in range(len(run) - len(word) + 1)
        if store.lazy_pinyin(word) == store.lazy_pinyin(run[i : i + len(word)])
    }
    assert "崇庆银行" in expected
    assert store._pinyin_matches(words, "、".join(runs)) == expected


def test_pinyin_keeps_homophones_phrases_and_boundaries():
    from src.personalization import store

    keywords = ["倍业思网络", "贝叶斯网络", "重庆银行", "贝叶斯", "ASR测试"]
    assert store._pinyin_matches(keywords, "去重庆银行、背夜思网络") == {
        "倍业思网络",
        "贝叶斯网络",
        "重庆银行",
    }
    assert not store._pinyin_matches(keywords, "重庆，银行 背夜思-网络 ASR测试")


def test_pinyin_rule_edit_replaces_cached_trigger():
    rule_id = create_learned_rule(
        preferred_value="贝叶斯网络",
        avoid_values=(),
        keywords=("倍业思网络",),
        status="active",
    )
    assert search_rules("背夜思网络", fuzzy_enabled=False)
    update_learned_rule(
        rule_id=rule_id,
        preferred_value="贝叶斯网络",
        avoid_values=(),
        keywords=("语音识别",),
        status="active",
    )
    assert not search_rules("背夜思网络", fuzzy_enabled=False)
    assert not search_rules("", "羽音识别", fuzzy_enabled=False)
    assert search_rules("羽音识别", fuzzy_enabled=False)


def test_manual_rule_splits_embedded_line_breaks():
    create_learned_rule(
        preferred_value="使用上下文格式",
        avoid_values=("旧格式一\r旧格式二\n旧格式三",),
        keywords=("上下文一\r\n上下文二",),
        status="active",
    )

    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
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


def test_reverting_learned_correction_retracts_its_rule():
    event_id = _reflect_rule("session-reverted", _proposal(), 10)
    assert search_rules("Type Script")

    assert record_correction(
        session_id="session-reverted",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="Type Script",
        observed_at=20,
    )

    assert search_rules("Type Script") == []
    assert lease_due_corrections(now=21, settle_seconds=0) == []
    with state_db.connection() as database:
        assert database.execute("SELECT COUNT(*) FROM rule_evidence").fetchone()[0] == 0
        assert database.execute("SELECT COUNT(*) FROM learned_rules").fetchone()[0] == 0
        row = database.execute(
            "SELECT event_revision, processed_revision FROM correction_events WHERE id = ?",
            (event_id,),
        ).fetchone()
    assert tuple(row) == (2, 2)


def test_revising_one_of_two_corrections_reduces_rule_evidence():
    _reflect_rule("session-first", _proposal(), 10)
    _reflect_rule("session-second", _proposal(), 20)
    assert search_rules("Type Script")

    assert record_correction(
        session_id="session-first",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="Type Script",
        observed_at=30,
    )

    with state_db.connection() as database:
        row = database.execute(
            "SELECT evidence_count, status FROM learned_rules"
        ).fetchone()
    assert tuple(row) == (1, "active")
    assert search_rules("Type Script")


def test_reverting_winning_correction_restores_still_supported_rule():
    _reflect_rule("session-original", _proposal(), 10)
    opposite = RuleProposal(
        preferred_value="Type Script",
        avoid_values=("TypeScript",),
        keywords=("TypeScript",),
    )
    _reflect_rule("session-opposite-1", opposite, 20)
    _reflect_rule("session-opposite-2", opposite, 30)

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
            "SELECT preferred_value, status FROM learned_rules"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("TypeScript", "active")]


def test_reflection_upsert_activates_and_retrieves_scoped_rule():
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
        classification="rule",
        proposal=_proposal(),
    )

    assert apply_reflection_outcomes(events, [outcome], now=25) == (1, 0, 1)
    matches = search_rules("我们用 Type Script 开发前端")

    assert len(matches) == 1
    assert matches[0].preferred_value == "TypeScript"
    assert "Type Script" in matches[0].matched_keywords
    with state_db.connection() as database:
        row = database.execute(
            "SELECT processed_revision, event_revision FROM correction_events"
        ).fetchone()
        rule = database.execute(
            "SELECT status, evidence_count, match_count FROM learned_rules"
        ).fetchone()
    assert tuple(row) == (1, 1)
    assert tuple(rule) == ("active", 1, 0)
    record_rule_usage([matches[0].id, matches[0].id], now=30)
    with state_db.connection() as database:
        usage = database.execute(
            "SELECT match_count, last_matched_at FROM learned_rules"
        ).fetchone()
    assert tuple(usage) == (1, 30.0)


def test_broad_style_rule_activates_from_first_evidence_event():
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
    style = RuleProposal(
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
                "rule",
                style,
            )
        ],
        now=11,
    )
    assert len(search_rules("请说明这个表达")) == 1

    apply_reflection_outcomes(
        [second],
        [
            ReflectionOutcome(
                second.id,
                second.event_revision,
                "rule",
                style,
            )
        ],
        now=13,
    )
    assert len(search_rules("请说明这个表达")) == 1


def test_conflicting_rule_waits_for_explicit_resolution():
    proposals = (
        RuleProposal(
            "TypeScript",
            ("TSF",),
            ("TypeScript", "TSF"),
        ),
        RuleProposal(
            "TSF",
            ("TypeScript",),
            ("TypeScript", "TSF"),
        ),
    )

    def reflect(session: str, proposal: RuleProposal, observed_at: float) -> None:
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
                    "rule",
                    proposal,
                )
            ],
            now=observed_at + 2,
        )

    reflect("session-1", proposals[0], 1)
    reflect("session-2", proposals[1], 10)
    assert [item.preferred_value for item in search_rules("TypeScript TSF")] == [
        "TypeScript"
    ]

    reflect("session-3", proposals[1], 20)
    assert [item.preferred_value for item in search_rules("TypeScript TSF")] == [
        "TypeScript"
    ]
    pending = cast(
        list[dict[str, object]],
        get_learned_rules_snapshot(status="pending_conflict")["items"],
    )
    assert len(pending) == 1
    resolve_rule_conflict(int(cast(int, pending[0]["id"])), "use_new")
    assert [item.preferred_value for item in search_rules("TypeScript TSF")] == ["TSF"]
    with state_db.connection() as database:
        statuses = {
            row["preferred_value"]: row["status"]
            for row in database.execute(
                "SELECT preferred_value, status FROM learned_rules"
            )
        }
    assert statuses == {"TypeScript": "superseded", "TSF": "active"}


def test_conflict_later_and_keep_old_leave_original_active():
    _reflect_rule("original", _proposal(), 10)
    opposite = RuleProposal("Type Script", ("TypeScript",), ("TypeScript",))
    _reflect_rule("reversal", opposite, 20)
    conflicts = get_pending_rule_conflicts()
    assert len(conflicts) == 1
    old_rules = cast(list[dict[str, object]], conflicts[0]["old_rules"])
    new_rule = cast(dict[str, object], conflicts[0]["new_rule"])
    assert old_rules[0]["preferred_value"] == "TypeScript"
    new_id = int(cast(int, new_rule["id"]))
    resolve_rule_conflict(new_id, "later")
    assert len(get_pending_rule_conflicts()) == 1
    resolve_rule_conflict(new_id, "keep_old")
    assert get_pending_rule_conflicts() == []
    assert [item.preferred_value for item in search_rules("Type Script")] == [
        "TypeScript"
    ]
    _reflect_rule("reversal-again", opposite, 30)
    assert get_pending_rule_conflicts() == []


def test_rule_enabled_toggle_preserves_content_and_evidence():
    _reflect_rule("toggle", _proposal(), 10)
    before = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    rule_id = int(cast(int, before["id"]))
    assert set_learned_rule_enabled(rule_id, False) == "disabled"
    assert search_rules("Type Script") == []
    assert set_learned_rule_enabled(rule_id, True) == "active"
    after = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    for key in (
        "id",
        "preferred_value",
        "avoid_values",
        "keywords",
        "evidence_count",
        "match_count",
    ):
        assert after[key] == before[key]
    assert after["status"] == "active"
    with state_db.connection() as database:
        manual_override = database.execute(
            "SELECT manual_override FROM learned_rules WHERE id = ?", (rule_id,)
        ).fetchone()[0]
    assert manual_override == 1


def test_reenabling_superseded_rule_routes_to_conflict_resolution():
    _reflect_rule("original", _proposal(), 10)
    _reflect_rule(
        "reversal", RuleProposal("Type Script", ("TypeScript",), ("TypeScript",)), 20
    )
    pending = cast(dict[str, object], get_pending_rule_conflicts()[0]["new_rule"])
    new_id = int(cast(int, pending["id"]))
    resolve_rule_conflict(new_id, "use_new")
    items = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    old = next(item for item in items if item["preferred_value"] == "TypeScript")
    old_id = int(cast(int, old["id"]))
    assert old["status"] == "superseded"
    assert set_learned_rule_enabled(old_id, True) == "pending_conflict"
    conflicts = get_pending_rule_conflicts()
    assert len(conflicts) == 1
    assert cast(dict[str, object], conflicts[0]["new_rule"])["id"] == old_id
    assert cast(list[dict[str, object]], conflicts[0]["old_rules"])[0]["id"] == new_id
    resolve_rule_conflict(old_id, "use_new")
    statuses = {
        item["preferred_value"]: item["status"]
        for item in cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    }
    assert statuses == {"TypeScript": "active", "Type Script": "superseded"}


def test_enabling_disabled_rule_with_reversal_requires_conflict_resolution():
    old_id = create_learned_rule(
        preferred_value="Old",
        avoid_values=["New"],
        keywords=["Old"],
        status="disabled",
    )
    create_learned_rule(
        preferred_value="New",
        avoid_values=["Old"],
        keywords=["New"],
        status="active",
    )
    assert set_learned_rule_enabled(old_id, True) == "pending_conflict"
    pending = cast(dict[str, object], get_pending_rule_conflicts()[0]["new_rule"])
    assert pending["id"] == old_id


def test_editing_superseded_rule_keeps_it_off():
    _reflect_rule("original", _proposal(), 10)
    _reflect_rule(
        "reversal", RuleProposal("Type Script", ("TypeScript",), ("TypeScript",)), 20
    )
    pending = cast(dict[str, object], get_pending_rule_conflicts()[0]["new_rule"])
    new_id = int(cast(int, pending["id"]))
    resolve_rule_conflict(new_id, "use_new")
    old = next(
        item
        for item in cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
        if item["preferred_value"] == "TypeScript"
    )
    update_learned_rule(
        rule_id=int(cast(int, old["id"])),
        preferred_value="TypeScript",
        avoid_values=["Type Script"],
        keywords=["edited trigger"],
        status="superseded",
    )
    updated = next(
        item
        for item in cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
        if item["preferred_value"] == "TypeScript"
    )
    assert updated["status"] == "superseded"
    assert updated["keywords"] == ["edited trigger"]
    with pytest.raises(ValueError, match="status changed"):
        update_learned_rule(
            rule_id=new_id,
            preferred_value="Type Script",
            avoid_values=["TypeScript"],
            keywords=["TypeScript"],
            status="superseded",
        )


def _conflict_edit(rule: dict[str, object], **changes: object) -> RuleConflictEdit:
    return RuleConflictEdit(
        id=int(cast(int, rule["id"])),
        updated_at=float(cast(float, changes.get("updated_at", rule["updated_at"]))),
        preferred_value=cast(
            str, changes.get("preferred_value", rule["preferred_value"])
        ),
        avoid_values=tuple(
            cast(list[str], changes.get("avoid_values", rule["avoid_values"]))
        ),
        keywords=tuple(cast(list[str], changes.get("keywords", rule["keywords"]))),
    )


def test_conflict_edits_save_both_sides_and_preserve_evidence():
    _reflect_rule("original", _proposal(), 10)
    _reflect_rule(
        "reversal", RuleProposal("Type Script", ("TypeScript",), ("TypeScript",)), 20
    )
    conflict = get_pending_rule_conflicts()[0]
    new = cast(dict[str, object], conflict["new_rule"])
    old = cast(list[dict[str, object]], conflict["old_rules"])[0]
    new_id = int(cast(int, new["id"]))
    old_id = int(cast(int, old["id"]))
    save_rule_conflict_edits(
        new_id,
        _conflict_edit(
            new,
            preferred_value="Type Script edited",
            avoid_values=["Type Script typo"],
            keywords=["Type Script typo"],
        ),
        [
            _conflict_edit(
                old,
                preferred_value="TypeScript edited",
                avoid_values=["TypeScript typo"],
                keywords=["TypeScript typo"],
            )
        ],
    )
    assert get_pending_rule_conflicts() == []
    with state_db.connection() as database:
        rows = database.execute(
            "SELECT id, status, evidence_count, manual_override, user_reviewed "
            "FROM learned_rules ORDER BY id"
        ).fetchall()
        assert {int(row["id"]) for row in rows} == {old_id, new_id}
        assert all(
            row["status"] == "active"
            and row["evidence_count"] == 1
            and row["manual_override"] == 1
            and row["user_reviewed"] == 1
            for row in rows
        )
    assert "TypeScript edited" in [
        rule.preferred_value for rule in search_rules("TypeScript typo")
    ]
    assert "Type Script edited" in [
        rule.preferred_value for rule in search_rules("Type Script typo")
    ]


def test_conflict_edits_reject_unresolved_and_stale_changes_atomically():
    _reflect_rule("original", _proposal(), 10)
    _reflect_rule(
        "reversal", RuleProposal("Type Script", ("TypeScript",), ("TypeScript",)), 20
    )
    conflict = get_pending_rule_conflicts()[0]
    new = cast(dict[str, object], conflict["new_rule"])
    old = cast(list[dict[str, object]], conflict["old_rules"])[0]
    new_id = int(cast(int, new["id"]))
    with pytest.raises(ValueError, match="still conflict"):
        save_rule_conflict_edits(
            new_id,
            _conflict_edit(new, keywords=["new trigger"]),
            [_conflict_edit(old, keywords=["old trigger"])],
        )
    assert len(get_pending_rule_conflicts()) == 1
    with pytest.raises(ValueError, match="reload"):
        save_rule_conflict_edits(
            new_id,
            _conflict_edit(new, updated_at=0),
            [_conflict_edit(old)],
        )
    assert get_pending_rule_conflicts()[0] == conflict


def test_conflict_edit_leaves_unchanged_old_rule_learning_enabled():
    _reflect_rule("original", _proposal(), 10)
    _reflect_rule(
        "reversal", RuleProposal("Type Script", ("TypeScript",), ("TypeScript",)), 20
    )
    conflict = get_pending_rule_conflicts()[0]
    new = cast(dict[str, object], conflict["new_rule"])
    old = cast(list[dict[str, object]], conflict["old_rules"])[0]
    save_rule_conflict_edits(
        int(cast(int, new["id"])),
        _conflict_edit(
            new,
            preferred_value="Type Script revised",
            avoid_values=["TypeScript typo"],
        ),
        [_conflict_edit(old)],
    )
    with state_db.connection() as database:
        row = database.execute(
            "SELECT manual_override, updated_at FROM learned_rules WHERE id = ?",
            (int(cast(int, old["id"])),),
        ).fetchone()
    assert row is not None
    assert row["manual_override"] == 0
    assert row["updated_at"] == old["updated_at"]


def test_conflict_edits_include_every_opposing_rule():
    create_learned_rule(
        preferred_value="Alpha",
        avoid_values=["Beta"],
        keywords=["Alpha"],
        status="active",
    )
    create_learned_rule(
        preferred_value="Gamma",
        avoid_values=["Beta"],
        keywords=["Gamma"],
        status="active",
    )
    pending_id = create_learned_rule(
        preferred_value="Beta",
        avoid_values=["Alpha"],
        keywords=["Beta"],
        status="active",
    )
    conflict = get_pending_rule_conflicts()[0]
    new = cast(dict[str, object], conflict["new_rule"])
    old = cast(list[dict[str, object]], conflict["old_rules"])
    assert len(old) == 2
    with pytest.raises(ValueError, match="reload"):
        save_rule_conflict_edits(
            pending_id,
            _conflict_edit(new, avoid_values=["Beta typo"]),
            [_conflict_edit(old[0], avoid_values=["Alpha typo"])],
        )
    save_rule_conflict_edits(
        pending_id,
        _conflict_edit(new, avoid_values=["Beta typo"]),
        [
            _conflict_edit(rule, avoid_values=[f"{rule['preferred_value']} typo"])
            for rule in old
        ],
    )
    assert get_pending_rule_conflicts() == []
    assert (
        len(cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])) == 3
    )


def test_pending_conflict_activates_when_old_evidence_is_retracted():
    _reflect_rule("original", _proposal(), 10)
    opposite = RuleProposal("Type Script", ("TypeScript",), ("TypeScript",))
    _reflect_rule("reversal", opposite, 20)
    assert get_pending_rule_conflicts()
    assert record_correction(
        session_id="original",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="Type Script",
        observed_at=30,
    )
    assert get_pending_rule_conflicts() == []
    assert [item.preferred_value for item in search_rules("TypeScript")] == [
        "Type Script"
    ]


def test_rule_requires_valid_trigger_even_when_avoidance_is_empty():
    assert record_correction(
        session_id="no-trigger",
        asr_text="旧词",
        committed_text="旧词",
        corrected_text="新词",
        observed_at=10,
    )
    event = lease_due_corrections(now=11, settle_seconds=0)[0]
    result = apply_reflection_outcomes(
        [event],
        [
            ReflectionOutcome(
                event.id,
                event.event_revision,
                "rule",
                RuleProposal("新词", (), ("!",)),
            )
        ],
        now=12,
    )
    assert result == (1, 0, 0)
    assert get_learned_rules_snapshot()["total"] == 0


def test_discard_pending_corrections_blocks_late_results_and_preserves_history():
    _reflect_rule("already-learned", _proposal(), 1)
    for index in range(3):
        record_correction(
            session_id=f"pending-{index}",
            asr_text="原文",
            committed_text="原文",
            corrected_text="修改",
            observed_at=10 + index,
        )
    leased = lease_due_corrections(now=20, settle_seconds=0, batch_size=2)
    assert len(leased) == 2
    mark_correction_failure(leased[:1], "TimeoutError", now=20)

    assert discard_pending_corrections() == {"discarded": 3}
    assert discard_pending_corrections() == {"discarded": 0}
    corrections = cast(
        dict[str, int], get_reflection_store_snapshot(now=21)["corrections"]
    )
    assert corrections["pending"] == 0
    assert lease_due_corrections(now=1000, settle_seconds=0) == []
    outcomes = [
        ReflectionOutcome(event.id, event.event_revision, "rule", _proposal())
        for event in leased
    ]
    assert apply_reflection_outcomes(leased, outcomes, now=22) == (0, 2, 0)
    mark_correction_failure(leased, "LateFailure", now=23)
    with state_db.connection() as database:
        assert (
            database.execute("SELECT COUNT(*) FROM correction_events").fetchone()[0]
            == 4
        )
        assert database.execute("SELECT COUNT(*) FROM learned_rules").fetchone()[0] == 1
        assert (
            database.execute(
                "SELECT COUNT(*) FROM correction_events WHERE attempt_count <> 0 "
                "OR next_attempt_at <> 0 OR lease_until <> 0 OR last_error IS NOT NULL"
            ).fetchone()[0]
            == 0
        )

    record_correction(
        session_id="pending-0",
        asr_text="原文",
        committed_text="原文",
        corrected_text="新的修改",
        observed_at=30,
    )
    assert len(lease_due_corrections(now=40, settle_seconds=0)) == 1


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
        "rule",
        _proposal(),
    )

    assert apply_reflection_outcomes(events, [outcome], now=22) == (0, 1, 0)
    with state_db.connection() as database:
        assert database.execute("SELECT COUNT(*) FROM learned_rules").fetchone()[0] == 0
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


def test_rule_crud_and_full_personalization_clear():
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
                "rule",
                _proposal(),
            )
        ],
        now=3,
    )
    items = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    rule_id = int(cast(int, items[0]["id"]))

    update_learned_rule(
        rule_id=rule_id,
        preferred_value="TypeScript SDK",
        avoid_values=("Type Script SDK",),
        keywords=("Type Script SDK",),
        status="disabled",
    )
    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert item["preferred_value"] == "TypeScript SDK"
    assert item["status"] == "disabled"
    assert item["keywords"] == ["Type Script SDK"]

    assert delete_learned_rule(rule_id)
    assert not delete_learned_rule(rule_id)
    assert get_learned_rules_snapshot()["total"] == 0

    counts = clear_personalization_data()
    assert counts == {"corrections": 1, "rules": 0, "reflection_runs": 0}
    corrections = cast(
        dict[str, int], get_reflection_store_snapshot(now=10)["corrections"]
    )
    assert corrections["total"] == 0


def test_manual_edit_remains_authoritative_after_later_reflection():
    _reflect_rule("session-before-edit", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    rule_id = int(cast(int, item["id"]))
    update_learned_rule(
        rule_id=rule_id,
        preferred_value="TypeScript",
        avoid_values=("TS",),
        keywords=("manual context",),
        status="disabled",
    )

    _reflect_rule("session-after-edit", _proposal(), 20)

    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert item["status"] == "disabled"
    assert item["avoid_values"] == ["TS"]
    assert item["keywords"] == ["manual context"]
    assert item["evidence_count"] == 1


def test_reverting_evidence_preserves_manually_edited_rule():
    _reflect_rule("session-manual", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    update_learned_rule(
        rule_id=int(cast(int, item["id"])),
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

    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert item["status"] == "active"
    assert item["avoid_values"] == ["TS"]
    assert item["evidence_count"] == 0


def test_manual_active_rule_wins_over_conflicting_automatic_reflection():
    _reflect_rule("session-original", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    update_learned_rule(
        rule_id=int(cast(int, item["id"])),
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("Type Script",),
        status="active",
    )
    opposite = RuleProposal(
        preferred_value="Type Script",
        avoid_values=("TypeScript",),
        keywords=("TypeScript",),
    )

    _reflect_rule("session-opposite-1", opposite, 20)
    _reflect_rule("session-opposite-2", opposite, 30)

    with state_db.connection() as database:
        statuses = {
            str(row["preferred_value"]): str(row["status"])
            for row in database.execute(
                "SELECT preferred_value, status FROM learned_rules"
            )
        }
    assert statuses == {"TypeScript": "active", "Type Script": "pending_conflict"}


def test_manual_rename_suppresses_old_rule_from_future_reflection():
    _reflect_rule("session-before-rename", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    update_learned_rule(
        rule_id=int(cast(int, item["id"])),
        preferred_value="TypeScript SDK",
        avoid_values=("Type Script SDK",),
        keywords=("Type Script SDK",),
        status="active",
    )

    _reflect_rule("session-after-rename", _proposal(), 20)

    items = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["preferred_value"] == "TypeScript SDK"
    assert items[0]["status"] == "active"


def test_manual_delete_suppresses_relearning_until_explicitly_recreated():
    _reflect_rule("session-before-delete", _proposal(), 10)
    item = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])[0]
    assert delete_learned_rule(int(cast(int, item["id"])))

    _reflect_rule("session-after-delete", _proposal(), 20)
    assert get_learned_rules_snapshot()["total"] == 0

    rule_id = create_learned_rule(
        preferred_value="TypeScript",
        avoid_values=("Type Script",),
        keywords=("Type Script",),
        status="active",
    )
    _reflect_rule("session-after-recreate", _proposal(), 30)
    items = cast(list[dict[str, object]], get_learned_rules_snapshot()["items"])
    assert len(items) == 1
    assert items[0]["id"] == rule_id
    assert items[0]["evidence_count"] == 0

    clear_personalization_data()
    _reflect_rule("session-after-clear", _proposal(), 40)
    assert get_learned_rules_snapshot()["total"] == 1
