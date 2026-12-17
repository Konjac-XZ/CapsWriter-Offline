import json
from pathlib import Path

import pytest

from src.infra import finalized_history, state_db
from src.polish import history


@pytest.fixture(autouse=True)
def isolate_state_database(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")


def test_history_round_trip_is_bounded_and_versioned(monkeypatch, tmp_path: Path):
    state_path = tmp_path / "State" / "finalized_history.json"
    monkeypatch.setattr(finalized_history, "history_file_path", lambda: state_path)

    items = [f"第 {index} 条" for index in range(105)]

    assert finalized_history.save_finalized_history(items) is True
    loaded = finalized_history.load_finalized_history()
    assert [item.current_text for item in loaded] == items[-100:]
    with state_db.connection() as database:
        schema_version = database.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()["value"]
    assert schema_version == str(state_db.SCHEMA_VERSION)


def test_history_round_trip_preserves_polish_context_snapshot():
    item = finalized_history.FinalizedHistoryItem(
        original_text="当前上屏",
        current_text="当前上屏",
        asr_text="当前识别",
        polish_textbox_context="前文<|caret|>后文",
        polish_history_context=("更早上屏", "最近上屏"),
        session_id="session-context",
    )

    assert finalized_history.save_finalized_history([item]) is True

    loaded = finalized_history.load_finalized_history()
    assert loaded[0].polish_textbox_context == "前文<|caret|>后文"
    assert loaded[0].polish_history_context == ("更早上屏", "最近上屏")


def test_invalid_history_state_is_treated_as_empty(monkeypatch, tmp_path: Path):
    state_path = tmp_path / "finalized_history.json"
    state_path.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(finalized_history, "history_file_path", lambda: state_path)

    assert finalized_history.load_finalized_history() == []


def test_history_loader_ignores_invalid_items(monkeypatch, tmp_path: Path):
    state_path = tmp_path / "finalized_history.json"
    state_path.write_text(
        json.dumps(
            {"version": 1, "items": [" 第一条 ", "", None, 42, "第二条"]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(finalized_history, "history_file_path", lambda: state_path)

    assert [
        item.current_text for item in finalized_history.load_finalized_history()
    ] == ["第一条", "第二条"]


def test_polish_history_survives_restart_and_clear_is_persistent(
    monkeypatch, tmp_path: Path
):
    state_path = tmp_path / "State" / "finalized_history.json"
    monkeypatch.setattr(finalized_history, "history_file_path", lambda: state_path)
    monkeypatch.setattr(
        history, "load_finalized_history", finalized_history.load_finalized_history
    )
    monkeypatch.setattr(
        history, "save_finalized_history", finalized_history.save_finalized_history
    )
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {"history": {"enabled": True, "max_size": 2}},
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", False)

    history.record_finalized_text("第一条")
    history.record_finalized_text("第二条")
    history.record_finalized_text("第三条")

    # Reset the process-local cache to simulate a fresh application process.
    history._finalized_history = []
    history._history_loaded = False
    assert history.get_finalized_history() == ["第二条", "第三条"]

    assert history.clear_finalized_history() == 2
    history._finalized_history = []
    history._history_loaded = False
    assert history.get_finalized_history() == []


def test_history_clear_failure_preserves_process_memory(monkeypatch) -> None:
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {"history": {"enabled": True, "max_size": 5}},
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    item = finalized_history.FinalizedHistoryItem("保留", "保留", asr_text="保留")
    monkeypatch.setattr(history, "_finalized_history", [item])
    monkeypatch.setattr(history, "_history_loaded", True)
    monkeypatch.setattr(history, "save_finalized_history", lambda _items: False)

    assert history.clear_finalized_history() is None
    assert history.get_finalized_history() == ["保留"]


def test_history_update_failure_restores_process_memory(monkeypatch) -> None:
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {"history": {"enabled": True, "max_size": 5}},
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    item = finalized_history.FinalizedHistoryItem(
        "原文", "原文", asr_text="原文", session_id="session-1"
    )
    monkeypatch.setattr(history, "_finalized_history", [item])
    monkeypatch.setattr(history, "_history_loaded", True)
    monkeypatch.setattr(history, "save_finalized_history", lambda _items: False)

    assert history.update_finalized_text("session-1", "修改") is False
    assert item.current_text == "原文"
    assert item.tracking_status == "unchanged"


def test_tsf_edit_updates_history_and_exposes_before_after(monkeypatch, tmp_path: Path):
    state_path = tmp_path / "State" / "finalized_history.json"
    monkeypatch.setattr(finalized_history, "history_file_path", lambda: state_path)
    monkeypatch.setattr(
        history, "load_finalized_history", finalized_history.load_finalized_history
    )
    monkeypatch.setattr(
        history, "save_finalized_history", finalized_history.save_finalized_history
    )
    monkeypatch.setattr(
        history, "_cfg", lambda: {"history": {"enabled": True, "max_size": 5}}
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", False)

    history.record_finalized_text("我们使用 TypeScript 实现", "session-1")
    assert history.update_finalized_text("session-1", "我们使用 TSF 实现")
    assert history.get_finalized_history() == [
        "语音上屏：我们使用 TypeScript 实现\n用户改为：我们使用 TSF 实现"
    ]


@pytest.mark.parametrize(
    ("original", "current"),
    [
        ("只是删除句号。", "只是删除句号"),
        ("把句号换成问号。", "把句号换成问号？"),
        ("保留正文。”", "保留正文"),
        ("原本没有标点", "原本没有标点！"),
        ("筛出来了一些 CVE。", "筛出来了一些 CVE："),
        ("你好，世界。", "你好世界。"),
        ("OpenAI，又译开放人工智能研究中心。", "OpenAI 又译开放人工智能研究中心。"),
        ("闲聊 Black Hat", "闲聊：Black Hat"),
        ("第一项；第二项。", "第一项，第二项。"),
        ("使用「候选」筛选。", "使用候选筛选！"),
        ("你好世界。", "你好 世界。"),
        ("hello world", "helloworld"),
        ("第一项第二项", "第一项\t第二项"),
        ("第一行第二行", "第一行\n第二行"),
        ("第一行 第二行", "第一行\r\n\t第二行"),
        ("你好，世界。", "你好\n\t世界！"),
        ("你好世界", "你好\u3000世界"),
    ],
)
def test_punctuation_only_edit_is_not_captured(
    monkeypatch, original: str, current: str
):
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {
            "history": {"enabled": True, "max_size": 5},
            "personalization": {"enabled": True},
        },
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", True)
    corrections = []
    monkeypatch.setattr(
        "src.personalization.record_correction",
        lambda **kwargs: corrections.append(kwargs),
    )

    history.record_finalized_text(original, "session-1")
    assert history.update_finalized_text("session-1", current)

    item = history._finalized_history[0]
    assert item.current_text == current
    assert item.tracking_status == "unchanged"
    assert history.get_finalized_history() == [current]
    assert corrections == []


@pytest.mark.parametrize(
    ("original", "current"),
    [
        ("正文相同。", "正文已经不同。"),
        ("version 1.0。", "version 1.1。"),
        ("你好世界。", "你好 新世界。"),
    ],
)
def test_non_terminal_edit_is_still_captured(monkeypatch, original: str, current: str):
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {
            "history": {"enabled": True, "max_size": 5},
            "personalization": {"enabled": True},
        },
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", True)
    corrections = []
    monkeypatch.setattr(
        "src.personalization.record_correction",
        lambda **kwargs: corrections.append(kwargs),
    )

    history.record_finalized_text(original, "session-1")
    assert history.update_finalized_text("session-1", current)

    item = history._finalized_history[0]
    assert item.tracking_status == "edited"
    assert history.get_finalized_history() == [
        f"语音上屏：{original}\n用户改为：{current}"
    ]
    assert corrections[-1]["corrected_text"] == current


@pytest.mark.parametrize("current", ["原始正文", "原始\t正文。", "原始\n正文。"])
def test_punctuation_only_edit_withdraws_pending_correction(monkeypatch, current):
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {
            "history": {"enabled": True, "max_size": 5},
            "personalization": {"enabled": True},
        },
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", True)
    corrections = []
    monkeypatch.setattr(
        "src.personalization.record_correction",
        lambda **kwargs: corrections.append(kwargs),
    )

    history.record_finalized_text("原始正文。", "session-1")
    assert history.update_finalized_text("session-1", "中间修改。")
    assert history.update_finalized_text("session-1", current)

    item = history._finalized_history[0]
    assert item.current_text == current
    assert item.tracking_status == "unchanged"
    assert [event["corrected_text"] for event in corrections] == [
        "中间修改。",
        "原始正文。",
    ]


def test_empty_tsf_update_is_ignored(monkeypatch):
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {
            "history": {"enabled": True, "max_size": 5},
            "personalization": {"enabled": True},
        },
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", True)
    saved = []
    monkeypatch.setattr(
        history,
        "save_finalized_history",
        lambda items: saved.append(list(items)) or True,
    )
    corrections = []
    monkeypatch.setattr(
        "src.personalization.record_correction",
        lambda **kwargs: corrections.append(kwargs),
    )

    history.record_finalized_text("提交后被输入框清空的内容", "session-1")
    assert history.update_finalized_text("session-1", "  \n") is False

    item = history._finalized_history[0]
    assert item.current_text == "提交后被输入框清空的内容"
    assert item.tracking_status == "unchanged"
    assert history.get_finalized_history() == ["提交后被输入框清空的内容"]
    assert len(saved) == 1
    assert corrections == []


def test_legacy_deleted_history_item_is_omitted(monkeypatch):
    monkeypatch.setattr(
        history, "_cfg", lambda: {"history": {"enabled": True, "max_size": 5}}
    )
    monkeypatch.setattr(
        history,
        "_finalized_history",
        [
            finalized_history.FinalizedHistoryItem(
                original_text="旧记录",
                current_text="",
                tracking_status="deleted",
            )
        ],
    )
    monkeypatch.setattr(history, "_history_loaded", True)

    assert history.get_finalized_history() == []


def test_tsf_edit_survives_short_history_eviction_in_correction_journal(
    monkeypatch, tmp_path: Path
):
    state_path = tmp_path / "State" / "finalized_history.json"
    monkeypatch.setattr(finalized_history, "history_file_path", lambda: state_path)
    monkeypatch.setattr(
        history, "load_finalized_history", finalized_history.load_finalized_history
    )
    monkeypatch.setattr(
        history, "save_finalized_history", finalized_history.save_finalized_history
    )
    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {
            "history": {"enabled": True, "max_size": 2},
            "personalization": {"enabled": True},
        },
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", False)

    history.record_finalized_text(
        "Type Skript",
        "session-1",
        asr_text="泰普斯克瑞普特",
        polish_textbox_context="前文<|caret|>后文",
        polish_history_context=["第一条上屏", "第二条上屏"],
    )
    assert history.update_finalized_text("session-1", "TypeScript")
    with state_db.connection() as database:
        saved_context = database.execute(
            "SELECT polish_textbox_context FROM finalized_history "
            "WHERE session_id = 'session-1'"
        ).fetchone()[0]
    for index in range(25):
        history.record_finalized_text(f"后续 {index}")

    assert len(history.get_finalized_history()) == 2
    with state_db.connection() as database:
        correction = database.execute(
            "SELECT asr_text, polish_textbox_context, "
            "polish_history_context_json, committed_text, corrected_text "
            "FROM correction_events"
        ).fetchone()
    assert tuple(correction) == (
        "泰普斯克瑞普特",
        "前文<|caret|>后文",
        '["第一条上屏","第二条上屏"]',
        "Type Skript",
        "TypeScript",
    )
    assert saved_context == "前文<|caret|>后文"


def test_history_binding_serializes_live_read_and_edit(monkeypatch):
    monkeypatch.setattr(history, "_cfg", lambda: {"history": {"enabled": True}})
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_history_loaded", True)
    monkeypatch.setattr(history, "_finalized_history", [])
    observations = []

    def read(session_id):
        observations.append((session_id, history._history_lock.locked()))
        return "early edit"

    history.record_finalized_text("source", "session", get_tracked_text=read)
    assert observations == [("session", True)]
    assert history.get_finalized_history() == ["语音上屏：source\n用户改为：early edit"]
    assert history.update_finalized_text("session", "later edit")
    assert history.get_finalized_history() == ["语音上屏：source\n用户改为：later edit"]


def test_correction_observed_before_history_binding_is_journaled(monkeypatch):
    class AlreadyEditedBridge:
        def get_tracked_text(self, session_id):
            assert session_id == "session-race"
            return "TypeScript"

    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {
            "history": {"enabled": True, "max_size": 20},
            "personalization": {"enabled": True},
        },
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", False)

    history.record_finalized_text(
        "Type Skript",
        "session-race",
        asr_text="泰普斯克瑞普特",
        get_tracked_text=AlreadyEditedBridge().get_tracked_text,
    )

    with state_db.connection() as database:
        correction = database.execute(
            "SELECT asr_text, committed_text, corrected_text FROM correction_events"
        ).fetchone()
    assert tuple(correction) == ("泰普斯克瑞普特", "Type Skript", "TypeScript")


def test_trailing_punctuation_edit_before_history_binding_is_not_captured(monkeypatch):
    class AlreadyEditedBridge:
        def get_tracked_text(self, session_id):
            assert session_id == "session-race"
            return "删掉句末标点"

    monkeypatch.setattr(
        history,
        "_cfg",
        lambda: {
            "history": {"enabled": True, "max_size": 20},
            "personalization": {"enabled": True},
        },
    )
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_history_loaded", False)

    history.record_finalized_text(
        "删掉句末标点。",
        "session-race",
        asr_text="删掉句末标点",
        get_tracked_text=AlreadyEditedBridge().get_tracked_text,
    )

    item = history._finalized_history[0]
    assert item.current_text == "删掉句末标点"
    assert item.tracking_status == "unchanged"
    with state_db.connection() as database:
        correction_count = database.execute(
            "SELECT COUNT(*) FROM correction_events"
        ).fetchone()[0]
    assert correction_count == 0
