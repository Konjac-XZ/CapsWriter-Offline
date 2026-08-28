from src.tsf_ipc.context_snapshot import TsfContextSnapshot
from src.tsf_ipc.text_reconciler import IncrementalTextTracker, reconcile_tracked_text


def _snapshot(text: str, target: str) -> TsfContextSnapshot:
    start = text.index(target)
    end = start + len(target)
    return TsfContextSnapshot(text, end, start, end)


def _current(text: str) -> TsfContextSnapshot:
    return TsfContextSnapshot(text, 0, 0, 0)


def test_reconciles_replacement_at_target_start():
    baseline = _snapshot(
        "前文\n你好，这是我们的第一个测试。\n后文",
        "你好，这是我们的第一个测试。",
    )

    result = reconcile_tracked_text(
        baseline, _current("前文\n您好，这是我们的第一个测试。\n后文")
    )

    assert result is not None
    assert result.text == "您好，这是我们的第一个测试。"
    assert result.alignment_score > 0.9


def test_reconciles_explicit_whole_target_deletion():
    baseline = _snapshot("前文\n待删除内容。\n后文", "待删除内容。")

    result = reconcile_tracked_text(baseline, _current("前文\n\n后文"))

    assert result is not None
    assert result.text == ""


def test_rejects_unrelated_document_snapshot():
    baseline = _snapshot("前文\n目标内容。\n后文", "目标内容。")

    result = reconcile_tracked_text(baseline, _current("完全不同的文档内容"))

    assert result is None


def test_whitespace_anchor_does_not_validate_unrelated_whole_textbox_content():
    baseline_text = "我刚刚启用了它，但是用处貌似不大，没看到日志。\n\n"
    baseline = TsfContextSnapshot(
        baseline_text,
        len(baseline_text) - 2,
        0,
        len(baseline_text) - 2,
    )
    current = TsfContextSnapshot("修！\n\n", 2, 0, 2)

    assert reconcile_tracked_text(baseline, current) is None


def test_incremental_tracker_follows_repeated_rewrites():
    tracker = IncrementalTextTracker(
        _snapshot("固定前文\n第一版内容。\n固定后文", "第一版内容。")
    )

    first = tracker.advance(_current("固定前文\n第二版完全不同。\n固定后文"))
    second = tracker.advance(
        _snapshot("固定前文也被修改\n最终结果。\n固定后文", "最终结果。")
    )

    assert first is not None
    assert first.text == "第二版完全不同。"
    assert second is not None
    assert second.text == "最终结果。"


def test_incremental_tracker_does_not_advance_after_rejected_snapshot():
    baseline = _snapshot("前文\n目标文本。\n后文", "目标文本。")
    tracker = IncrementalTextTracker(baseline)

    assert tracker.advance(_current("不相关文档")) is None
    result = tracker.advance(_current("前文\n用户改写。\n后文"))

    assert result is not None
    assert result.text == "用户改写。"


def test_incremental_tracker_accepts_bounded_selection_only_rebase_confirmation():
    text = "前文\n这是一次尝试。\n后文"
    start = text.index("这是一次尝试")
    old_end = start + len("这是一次尝试")
    tracker = IncrementalTextTracker(TsfContextSnapshot(text, old_end, start, old_end))
    current = TsfContextSnapshot(text, old_end + 1, start, old_end + 1)

    result = tracker.advance(current)

    assert result is not None
    assert result.text == "这是一次尝试。"
    assert tracker.snapshot.selection_end == old_end + 1


def test_incremental_tracker_rejects_selection_only_rebase_across_line():
    text = "目标文本\n下一行"
    tracker = IncrementalTextTracker(TsfContextSnapshot(text, 4, 0, 4))

    result = tracker.advance(TsfContextSnapshot(text, 5, 0, 5))

    assert result is not None
    assert result.text == "目标文本"
    assert tracker.snapshot.selection_end == 4


def test_diff_candidate_repairs_native_range_missing_replacement_prefix():
    baseline = _snapshot("前文\n你好，测试。\n后文", "你好，测试。")
    current_text = "前文\n您好，测试。\n后文"
    native_start = current_text.index("好，测试。")
    current = TsfContextSnapshot(
        current_text,
        native_start + len("好，测试。"),
        native_start,
        native_start + len("好，测试。"),
    )

    result = reconcile_tracked_text(baseline, current)

    assert result is not None
    assert result.text == "您好，测试。"
