from pathlib import Path
from uuid import UUID

import pytest

from src.infra.gui_output import gui_event, gui_log_event
from src.tsf_ipc.protocol import (
    HEADER,
    CompositionStyle,
    Frame,
    Operation,
    Status,
    decode_frame,
    encode_frame,
)


def test_native_wire_frames() -> None:
    path = Path(__file__).parents[1] / "native/tsf_speech_tip/tests/tsf_v1.hex"
    session = UUID("00112233-4455-6677-8899-aabbccddeeff")
    revision = 0x0102030405060708
    frames = [
        Frame(Operation.BEGIN, session, revision, "中🎤", CompositionStyle.POLISHING),
        Frame(
            Operation.QUERY_WORKSPACE_SYMBOL_CONTEXT | Operation.ACK_FLAG,
            session,
            revision,
            status=Status.EDIT_SESSION_TIMEOUT,
        ),
    ]
    for line, frame in zip(path.read_text("ascii").splitlines(), frames, strict=True):
        wire = bytes.fromhex(line)
        assert encode_frame(frame) == wire
        assert decode_frame(wire[: HEADER.size], wire[HEADER.size :]) == frame


def test_winui_wire_frames(capsys: pytest.CaptureFixture[str]) -> None:
    path = Path(__file__).parent / "fixtures/gui_v2.txt"
    gui_log_event("info", "wire.sample", "输入🎤\n下一行", "evt-1", count=3)
    gui_event("snapshot_error", error_type="ValueError", message="配置无效")
    assert capsys.readouterr().out.splitlines() == path.read_text("utf-8").splitlines()
