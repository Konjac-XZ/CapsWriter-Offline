from __future__ import annotations

import io
import json
import sys

from src.infra import gui_output


def test_v2_frame_bypasses_non_utf8_text_wrapper(monkeypatch) -> None:
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding="gbk", errors="strict")
    monkeypatch.setattr(sys, "stdout", stdout)

    gui_output.gui_event(
        "service_snapshot",
        snapshot={"temporary_hint": "希腊字符 ϸ 与中文"},
    )

    payload = raw.getvalue().decode("utf-8").removeprefix(gui_output.MARKER)
    frame = json.loads(payload)
    assert frame["protocol_version"] == 2
    assert frame["type"] == "service_snapshot"
    assert frame["snapshot"]["temporary_hint"] == "希腊字符 ϸ 与中文"


def test_empty_log_event_is_not_emitted(monkeypatch) -> None:
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)

    gui_output.gui_event(
        "log_event",
        level="INFO",
        event="test.empty",
        message="",
        event_id="event",
    )

    assert stdout.getvalue() == ""
