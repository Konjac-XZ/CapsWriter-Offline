import asyncio
import json
import logging
import uuid
from dataclasses import replace

import pytest

from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode

from src.infra.runtime_logging import TRACE_LEVEL
from src.polish.active_textbox_state import ActiveTextBoxState
from src.tsf_ipc import chatgpt_prediction
from src.polish.workspace_symbols import (
    WORKSPACE_SYMBOL_CACHE,
    WorkspaceSymbolContext,
)
from src.tsf_ipc.bridge import TsfSpeechTipBridge, _InputTarget
from src.tsf_ipc.context_snapshot import encode_context_snapshot
from src.tsf_ipc.protocol import (
    CompositionStyle,
    Frame,
    Operation,
    Status,
    TrackingSnapshotKind,
)
from src.tsf_ipc.text_reconciler import (
    IncrementalTextTracker,
    ReconciledText,
    TrackingProposal,
)
from src.tsf_ipc.windows_pipe import BrokerReply


@pytest.mark.parametrize("commit_ok", [True, False])
def test_tracking_baseline_precedes_commit_ack(enable_bridge, monkeypatch, commit_ok):
    class EarlyBaseline(FakeBroker):
        async def request(self, frame, timeout, **kwargs):
            if frame.operation == Operation.COMMIT:
                self.emit_event(
                    Frame(
                        Operation.TRACKING_SNAPSHOT,
                        frame.session_id,
                        3,
                        encode_context_snapshot("前文", "需要校验", "后文"),
                        TrackingSnapshotKind.BASELINE,
                    )
                )
            return await super().request(frame, timeout, **kwargs)

    broker = EarlyBaseline(
        responses={int(Operation.COMMIT): [Status.APPLIED if commit_ok else None]}
    )
    bridge = TsfSpeechTipBridge(broker)
    edits = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda sid, text: edits.append((sid, text)) or True,
    )

    async def exercise():
        assert await bridge.begin_or_revise("task", "需要校验")
        assert await bridge.commit("task") is commit_ok
        session = next(
            f.session_id for f in broker.frames if f.operation == Operation.COMMIT
        )
        assert bridge.take_committed_session_id("task") == (
            str(session) if commit_ok else None
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                session,
                4,
                encode_context_snapshot("前文", "需要校对", "后文"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        bridge._flush_tracking_snapshot(str(session))
        assert edits == ([(str(session), "需要校对")] if commit_ok else [])
        assert bridge.get_tracked_text(str(session)) == (
            "需要校对" if commit_ok else None
        )
        bridge.stop()

    asyncio.run(exercise())


def test_stale_flush_does_not_orphan_active_session_timer(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("first", "first text")
        assert await bridge.commit("first")
        old = bridge.take_committed_session_id("first")
        assert old
        assert await bridge.begin_or_revise("second", "second text")
        assert await bridge.commit("second")
        current = bridge.take_committed_session_id("second")
        assert current
        loop = asyncio.get_running_loop()
        schedule = loop.call_later
        timers = []

        def observe(delay, callback, *args, **kwargs):
            timer = schedule(delay, callback, *args, **kwargs)
            if callback == bridge._flush_tracking_snapshot:
                timers.append(timer)
            return timer

        monkeypatch.setattr(loop, "call_later", observe)
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(current),
                4,
                encode_context_snapshot("", "edited", ""),
                TrackingSnapshotKind.CURRENT,
            )
        )
        assert len(timers) == 1
        bridge._flush_tracking_snapshot(old)
        assert bridge.get_tracked_text(current) == "second text"
        assert not timers[0].cancelled()
        bridge.stop()
        assert timers[0].cancelled()
        assert bridge.get_tracked_text(current) is None

    asyncio.run(exercise())


class FakeBroker:
    startup_error: Exception | None = None

    def __init__(
        self,
        default_status: Status | None = Status.APPLIED,
        responses=None,
        *,
        process_id=1234,
        process_name="Editor.exe",
        response_text="",
    ):
        self.default_status = default_status
        self.responses = {
            int(operation): list(values)
            for operation, values in (responses or {}).items()
        }
        self.frames: list[Frame] = []
        self.event_handler = None
        self.process_id = process_id
        self.process_name = process_name
        self.response_text = response_text
        self.client_kinds = []

    def start(self, loop=None):
        return True

    def stop(self):
        return None

    async def request(
        self,
        frame,
        timeout,
        *,
        client_handle=None,
        client_kind=None,
    ):
        self.frames.append(frame)
        self.client_kinds.append(client_kind)
        responses = self.responses.get(int(frame.operation))
        response = responses.pop(0) if responses else self.default_status
        if isinstance(response, Exception):
            raise response
        if response is None:
            return None
        return BrokerReply(
            Frame(
                int(Operation.ACK_FLAG) | int(frame.operation),
                frame.session_id,
                frame.revision,
                text=self.response_text,
                status=response,
            ),
            process_id=self.process_id,
            process_name=self.process_name,
        )

    def broadcast(self, frame):
        self.frames.append(frame)
        return 1

    def set_event_handler(self, handler):
        self.event_handler = handler

    def emit_event(self, frame):
        assert self.event_handler is not None
        self.event_handler(frame)


class AffinityBroker(FakeBroker):
    def __init__(self):
        super().__init__(process_id=222, process_name="Code.exe")
        self.client_handles = []

    async def acquire(self, frame, timeout):
        self.frames.append(frame)
        return BrokerReply(
            Frame(
                int(Operation.ACK_FLAG) | int(frame.operation),
                frame.session_id,
                frame.revision,
                status=Status.APPLIED,
            ),
            process_id=self.process_id,
            process_name=self.process_name,
            client_handle=77,
            client_kind="vscode-companion/1",
        )

    async def request(
        self,
        frame,
        timeout,
        *,
        client_handle=None,
        client_kind=None,
    ):
        self.client_handles.append(client_handle)
        return await super().request(
            frame,
            timeout,
            client_handle=client_handle,
            client_kind=client_kind,
        )


class ReconnectingBroker(AffinityBroker):
    def __init__(self):
        super().__init__()
        self.process_name = "notepad++.exe"
        self.connection = 77
        self.connected = True
        self.fail_requests = False

    def has_client(self, client_handle):
        return self.connected and client_handle == self.connection

    async def acquire(self, frame, timeout):
        from dataclasses import replace

        return replace(
            await super().acquire(frame, timeout), client_handle=self.connection
        )

    async def request(self, frame, timeout, *, client_handle=None, client_kind=None):
        if self.fail_requests or (client_handle and not self.has_client(client_handle)):
            self.frames.append(frame)
            self.client_handles.append(client_handle)
            return None
        return await super().request(
            frame, timeout, client_handle=client_handle, client_kind=client_kind
        )


def test_disconnected_composition_does_not_block_new_tasks(enable_bridge):
    broker = ReconnectingBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("old", "draft")
        broker.fail_requests = True
        assert not await bridge.commit("old", "final")
        assert not await bridge.cancel("old")
        assert bridge.owns_task("old")
        broker.fail_requests = False
        broker.connection = 88
        assert not await bridge.begin_or_revise("old", "late revision")
        assert not bridge.owns_task("old")
        assert await bridge.begin_or_revise("new", "new draft")
        assert await bridge.commit("new", "new final")
        assert bridge.take_failed_termination_rollback("old")
        assert not bridge.take_confirmed_termination_rollback("old")

    asyncio.run(exercise())
    assert broker.client_handles[-3:] == [88, 88, 88]


def test_live_unresponsive_composition_still_blocks_replacement(enable_bridge):
    broker = ReconnectingBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("old", "draft")
        broker.fail_requests = True
        assert not await bridge.begin_or_revise("new", "replacement")
        assert bridge.owns_task("old")
        broker.fail_requests = False
        assert await bridge.begin_or_revise("new", "replacement")

    asyncio.run(exercise())


def test_disconnect_during_cancel_allows_next_task(enable_bridge):
    class DisconnectDuringCancel(ReconnectingBroker):
        async def request(self, frame, timeout, **kwargs):
            if frame.operation == Operation.CANCEL:
                self.connection = 88
                return None
            return await super().request(frame, timeout, **kwargs)

    broker = DisconnectDuringCancel()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("old", "draft")
        assert await bridge.begin_or_revise("new", "replacement")
        assert bridge.take_failed_termination_rollback("old")
        assert bridge.owns_task("new")

    asyncio.run(exercise())


def test_disconnect_suppresses_old_final_but_new_task_can_commit(
    enable_bridge, monkeypatch
):
    from src.pipeline import recv_result as pipeline

    broker = ReconnectingBroker()
    bridge = TsfSpeechTipBridge(broker)
    pasted = []

    async def paste(text):
        pasted.append(text)

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        assert await bridge.begin_or_revise("old", "draft")
        broker.connection = 88
        assert await pipeline._deliver_final(
            bridge, DictationTask("old", RecordingMode.POLISH), "final"
        ) is (pipeline.DeliveryOutcome.SUPPRESSED)
        assert await bridge.begin_or_revise("new", "next")
        assert await pipeline._deliver_final(
            bridge, DictationTask("new", RecordingMode.POLISH), "next final"
        ) is (pipeline.DeliveryOutcome.COMMITTED)

    asyncio.run(exercise())
    assert pasted == []


@pytest.mark.parametrize("disconnect", [False, True])
def test_uncertain_begin_and_failed_cancel_never_authorize_paste(
    enable_bridge, monkeypatch, disconnect
):
    from src.pipeline import recv_result as pipeline

    broker = ReconnectingBroker()
    broker.responses = {int(Operation.BEGIN): [None], int(Operation.CANCEL): [None] * 3}
    bridge = TsfSpeechTipBridge(broker)
    pasted = []

    async def paste(text):
        pasted.append(text)

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        assert not await bridge.begin_or_revise("old", "possibly inserted")
        if disconnect:
            broker.connection = 88
        assert await pipeline._deliver_final(
            bridge, DictationTask("old", RecordingMode.POLISH), "final"
        ) is (pipeline.DeliveryOutcome.SUPPRESSED)
        if disconnect:
            assert await bridge.begin_or_revise("new", "next")
        else:
            assert not await bridge.begin_or_revise("new", "next")

    asyncio.run(exercise())
    assert pasted == []


@pytest.mark.parametrize("operation", [Operation.BEGIN, Operation.REVISE])
def test_retirement_during_successful_ack_does_not_revive_state(
    enable_bridge, operation
):
    class RetiringBroker(ReconnectingBroker):
        async def request(self, frame, timeout, **kwargs):
            reply = await super().request(frame, timeout, **kwargs)
            if frame.operation == operation:
                self.connection = 88
                bridge.owns_task("old")
            return reply

    broker = RetiringBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        if operation == Operation.REVISE:
            assert await bridge.begin_or_revise("old", "draft")
        assert not await bridge.begin_or_revise("old", "updated")
        assert bridge._state is None
        assert bridge.take_failed_termination_rollback("old")

    asyncio.run(exercise())


def test_residual_native_composition_rejection_cannot_fallback(
    enable_bridge, monkeypatch
):
    from src.pipeline import recv_result as pipeline

    broker = ReconnectingBroker()
    broker.responses = {
        int(Operation.BEGIN): [Status.INACTIVE_SESSION],
        int(Operation.CANCEL): [Status.INACTIVE_SESSION] * 2,
    }
    bridge = TsfSpeechTipBridge(broker)

    async def paste(_text):
        pytest.fail("must not paste into an unresolved native composition")

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        assert not await bridge.begin_or_revise("new", "draft")
        assert await pipeline._deliver_final(
            bridge, DictationTask("new", RecordingMode.POLISH), "final"
        ) is (pipeline.DeliveryOutcome.SUPPRESSED)

    asyncio.run(exercise())


@pytest.mark.parametrize("defer_final", [False, True])
def test_successful_internal_cancel_overrides_concurrent_retirement(
    enable_bridge, monkeypatch, defer_final
):
    from src.pipeline import recv_result as pipeline

    class RetireDuringCancel(ReconnectingBroker):
        async def request(self, frame, timeout, **kwargs):
            reply = await super().request(frame, timeout, **kwargs)
            if frame.operation == Operation.CANCEL:
                self.connection = 88
                bridge.owns_task("old")
            return reply

    broker = RetireDuringCancel()
    monkeypatch.setattr(
        "src.tsf_ipc.bridge._foreground_target",
        lambda: _InputTarget(broker.process_id, 10, 20),
    )
    if defer_final:
        broker.process_name = "ChatGPT.exe"
    else:
        broker.responses = {int(Operation.BEGIN): [None]}
    bridge = TsfSpeechTipBridge(broker)
    pasted = []

    async def paste(text, *, allow_input):
        assert allow_input()
        pasted.append(text)
        return True

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        if defer_final:
            assert await bridge.begin_or_revise("old", "first line")
        assert not await bridge.begin_or_revise("old", "line 1\nline 2")
        assert await pipeline._deliver_final(
            bridge, DictationTask("old", RecordingMode.POLISH), "final"
        ) is (pipeline.DeliveryOutcome.FALLBACK_PASTED)

    asyncio.run(exercise())
    assert pasted == ["final"]


def test_broker_restart_during_acquire_does_not_start_old_request(enable_bridge):
    class RestartDuringAcquire(ReconnectingBroker):
        async def acquire(self, frame, timeout):
            reply = await super().acquire(frame, timeout)
            bridge.stop()
            return reply

    broker = RestartDuringAcquire()
    bridge = TsfSpeechTipBridge(broker)
    assert not asyncio.run(bridge.begin_or_revise("old", "draft"))
    assert all(frame.operation != Operation.BEGIN for frame in broker.frames)


def test_cancelled_previous_task_is_released_even_if_next_acquire_fails(enable_bridge):
    class UnavailableAcquire(ReconnectingBroker):
        available = True

        async def acquire(self, frame, timeout):
            if not self.available:
                return None
            return await super().acquire(frame, timeout)

    broker = UnavailableAcquire()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("old", "draft")
        broker.available = False
        assert not await bridge.begin_or_revise("new", "draft")
        assert not bridge.owns_task("old")
        broker.available = True
        broker.responses = {int(Operation.CANCEL): [Status.INACTIVE_SESSION]}
        assert await bridge.begin_or_revise("next", "draft")

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "status", [None, Status.EDIT_SESSION_TIMEOUT, Status.NO_CONTEXT]
)
@pytest.mark.parametrize("connected", [False, True])
def test_failed_acquire_cannot_bypass_unresolved_native_recovery(
    enable_bridge, monkeypatch, status, connected
):
    from dataclasses import replace
    from src.pipeline import recv_result as pipeline

    class RecoveryAcquire(ReconnectingBroker):
        recovering = False

        @property
        def client_count(self):
            return int(self.connected)

        async def acquire(self, frame, timeout):
            reply = await super().acquire(frame, timeout)
            if not self.recovering:
                return reply
            if status is None:
                return None
            return replace(reply, frame=replace(reply.frame, status=status))

    broker = RecoveryAcquire()
    bridge = TsfSpeechTipBridge(broker)
    pasted = []

    async def paste(text, *, allow_input):
        assert allow_input()
        pasted.append(text)
        return True

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        assert await bridge.begin_or_revise("old", "old draft")
        broker.connection = 88
        broker.connected = connected
        broker.recovering = True
        assert not await bridge.begin_or_revise("new", "new draft")
        result = await pipeline._deliver_final(
            bridge, DictationTask("new", RecordingMode.POLISH), "new final"
        )
        expected = (
            pipeline.DeliveryOutcome.FALLBACK_PASTED
            if status == Status.NO_CONTEXT
            else pipeline.DeliveryOutcome.SUPPRESSED
        )
        assert result is expected

    asyncio.run(exercise())
    assert pasted == (["new final"] if status == Status.NO_CONTEXT else [])


def test_failed_previous_cancel_also_suppresses_new_task_final(
    enable_bridge, monkeypatch
):
    from src.pipeline import recv_result as pipeline

    broker = ReconnectingBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def paste(_text):
        pytest.fail("must not paste while the preceding composition is still owned")

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        assert await bridge.begin_or_revise("old", "old draft")
        broker.fail_requests = True
        assert not await bridge.begin_or_revise("new", "new draft")
        assert await pipeline._deliver_final(
            bridge, DictationTask("new", RecordingMode.POLISH), "new final"
        ) is (pipeline.DeliveryOutcome.SUPPRESSED)

    asyncio.run(exercise())


@pytest.fixture
def enable_bridge(monkeypatch):
    monkeypatch.setattr(
        "src.tsf_ipc.bridge._foreground_target", lambda: _InputTarget(222, 10, 11)
    )
    monkeypatch.setattr("src.tsf_ipc.bridge.platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "src.tsf_ipc.bridge.Config.tsf_speech_tip_enabled", True, raising=False
    )
    monkeypatch.setattr(
        "src.tsf_ipc.bridge.Config.tsf_speech_tip_ack_timeout_ms", 25, raising=False
    )


class PredictionBroker(ReconnectingBroker):
    def __init__(self):
        super().__init__()
        self.process_name = "RoxyChrome.exe"
        self.response_text = encode_context_snapshot("下一条消息💬", "", "\ufffc\n\n")

    async def acquire(self, frame, timeout):
        reply = await super().acquire(frame, timeout)
        return replace(reply, frame=replace(reply.frame, text=self.response_text))

    async def request(self, frame, timeout, *, client_handle=None, **kwargs):
        reply = await super().request(frame, timeout, client_handle=client_handle)
        return replace(reply, client_handle=client_handle) if reply else None


@pytest.fixture
def prediction_editor(enable_bridge, monkeypatch):
    broker = PredictionBroker()
    target = _InputTarget(broker.process_id, 10, 11)
    editor = ActiveTextBoxState(
        source="uia",
        process_id=target.process_id,
        control_name="Work with ChatGPT",
        control_class_name="ProseMirror ProseMirror-focused",
        has_keyboard_focus=True,
        is_enabled=True,
        is_password=False,
    )
    notifications = []
    monkeypatch.setattr("src.tsf_ipc.bridge._foreground_target", lambda: target)
    monkeypatch.setattr(chatgpt_prediction, "get_active_textbox_state", lambda: editor)
    monkeypatch.setattr(
        chatgpt_prediction,
        "notify_ime_start",
        lambda hwnd: notifications.append((hwnd, len(broker.frames))) or True,
    )
    return broker, editor, notifications


@pytest.mark.parametrize("suffix", ["\ufffc\n", "\ufffc\n\n"])
def test_prediction_hidden_only_before_first_preview(prediction_editor, suffix):
    broker, _, notifications = prediction_editor
    broker.response_text = encode_context_snapshot("下一条消息💬", "", suffix)
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        snapshot = await bridge.query_context()
        assert snapshot and snapshot.text == "" and not notifications
        assert (
            snapshot.caret_offset
            == snapshot.selection_start
            == snapshot.selection_end
            == 0
        )
        assert await bridge.begin_or_revise("t", "第一版")
        assert await bridge.begin_or_revise("t", "第二版")
        assert await bridge.commit("t")

    asyncio.run(exercise())
    assert notifications == [(11, 3)]
    assert [f.operation for f in broker.frames] == [
        Operation.QUERY_CONTEXT,
        Operation.QUERY_CONTEXT,
        Operation.QUERY_CONTEXT,
        Operation.BEGIN,
        Operation.REVISE,
        Operation.COMMIT,
    ]
    assert broker.client_handles == [77] * 4


@pytest.mark.parametrize(
    "changes",
    [
        {"control_name": "Other editor"},
        {"control_class_name": "Other"},
        {"process_id": 99},
        {"has_keyboard_focus": False},
        {"is_password": None},
        {"is_password": True},
        {"is_enabled": False},
    ],
)
def test_other_controls_keep_context_and_no_key(
    prediction_editor, monkeypatch, changes
):
    broker, editor, notifications = prediction_editor
    monkeypatch.setattr(
        chatgpt_prediction,
        "get_active_textbox_state",
        lambda: replace(editor, **changes),
    )
    bridge = TsfSpeechTipBridge(broker)
    snapshot = asyncio.run(bridge.query_context())
    assert snapshot and snapshot.text == "下一条消息💬\ufffc\n\n"
    assert asyncio.run(bridge.begin_or_revise("t", "预览"))
    assert not notifications


@pytest.mark.parametrize("change", ["focus", "pipe", "contents", "restart"])
def test_prediction_target_changed_blocks_key_preview_and_paste(
    prediction_editor, monkeypatch, change
):
    broker, _, notifications = prediction_editor
    bridge = TsfSpeechTipBridge(broker)

    async def switch(process_id):
        if change == "focus":
            monkeypatch.setattr("src.tsf_ipc.bridge._foreground_target", lambda: None)
        elif change == "pipe":
            broker.connection += 1
        elif change == "restart":
            bridge.stop()
        else:
            broker.response_text = encode_context_snapshot("别的输入框", "", "\n")
        return True

    monkeypatch.setattr(chatgpt_prediction, "focused_chatgpt_composer", switch)
    assert not asyncio.run(bridge.begin_or_revise("t", "预览"))
    assert not asyncio.run(bridge.begin_or_revise("t", "再试"))
    assert not notifications and not bridge.can_fallback_to_foreground("t")
    assert all(f.operation == Operation.QUERY_CONTEXT for f in broker.frames)


@pytest.mark.parametrize(
    "prefix,selection,suffix,process",
    [
        ("", "", "\ufffc\n\n", "chrome.exe"),
        ("草稿", "", "\n\n", "RoxyChrome.exe"),
        ("草稿", "选区", "\ufffc\n\n", "msedge.exe"),
        ("草稿", "", "\ufffc\n\n", "ChatGPT.exe"),
        ("附件\ufffc", "", "\ufffc\n\n", "chrome.exe"),
        ("首段\n次段", "", "\ufffc\n\n", "chrome.exe"),
    ],
)
def test_prediction_shape_excludes_normal_content(prefix, selection, suffix, process):
    payload = encode_context_snapshot(prefix, selection, suffix)
    assert not chatgpt_prediction.has_prediction_shape(payload, 222, process)


def test_bridge_sends_full_text_revisions_then_commits(enable_bridge):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "第一版") is True
        assert (
            await bridge.begin_or_revise(
                "task-1", "完整的第二版", CompositionStyle.POLISHING
            )
            is True
        )
        assert await bridge.commit("task-1", "最终文本") is True

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.REVISE,
        Operation.REVISE,
        Operation.COMMIT,
    ]
    assert [frame.revision for frame in broker.frames] == [1, 2, 3, 4]
    assert [frame.text for frame in broker.frames] == [
        "第一版",
        "完整的第二版",
        "最终文本",
        "",
    ]
    assert len({frame.session_id for frame in broker.frames}) == 1
    assert [frame.status for frame in broker.frames] == [
        CompositionStyle.TRANSCRIPTION,
        CompositionStyle.POLISHING,
        CompositionStyle.POLISHING,
        0,
    ]


def test_bridge_keeps_the_acquired_companion_handle_for_the_session(enable_bridge):
    broker = AffinityBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "第一版") is True
        assert await bridge.begin_or_revise("task-1", "第二版") is True
        assert await bridge.commit("task-1", "第二版") is True

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.QUERY_CONTEXT,
        Operation.BEGIN,
        Operation.REVISE,
        Operation.REVISE,
        Operation.COMMIT,
    ]
    assert broker.client_handles == [77, 77, 77, 77]
    assert broker.frames[0].session_id == broker.frames[1].session_id
    assert broker.frames[0].status == 1


@pytest.mark.parametrize("change", ["window", "focus", "pid", "missing"])
def test_native_query_reserves_the_original_target(enable_bridge, monkeypatch, change):
    target = _InputTarget(222, 10, 11)

    class SwitchingBroker(ReconnectingBroker):
        async def acquire(self, frame, timeout):
            reply = await super().acquire(frame, timeout)
            current = {
                "window": _InputTarget(222, 12, 11),
                "focus": _InputTarget(222, 10, 12),
                "pid": target,
                "missing": None,
            }[change]
            monkeypatch.setattr(
                "src.tsf_ipc.bridge._foreground_target", lambda: current
            )
            return replace(
                reply, client_kind="tsf", process_id=333 if change == "pid" else 222
            )

    broker = SwitchingBroker()
    bridge = TsfSpeechTipBridge(broker)
    assert not asyncio.run(bridge.begin_or_revise("task", "draft"))
    assert not bridge.can_fallback_to_foreground("task")
    assert [frame.operation for frame in broker.frames] == [Operation.QUERY_CONTEXT]


@pytest.mark.parametrize("bad_text", ["a" * 17, "🎙" * 9, "\ud800"])
def test_local_begin_encoding_rejection_never_claims_session(
    enable_bridge, monkeypatch, bad_text
):
    monkeypatch.setattr("src.tsf_ipc.bridge.MAX_TEXT_BYTES", 32)
    broker = ReconnectingBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert not await bridge.begin_or_revise("too-large", bad_text)
        assert not bridge.owns_task("too-large")
        assert not bridge.can_fallback_to_foreground("too-large")
        bridge.release_input_target("too-large")
        assert not broker.frames
        assert await bridge.begin_or_revise("next", "🎙" * 8)
        assert [f.operation for f in broker.frames] == [
            Operation.QUERY_CONTEXT,
            Operation.BEGIN,
        ]

    asyncio.run(exercise())


def test_lost_reservation_cannot_fall_back_inside_same_hwnd(enable_bridge):
    class ChangedContext(ReconnectingBroker):
        async def acquire(self, frame, timeout):
            reply = await super().acquire(frame, timeout)
            return replace(
                reply,
                client_kind="tsf",
                frame=replace(reply.frame, status=Status.EDIT_SESSION_FAILED),
            )

    broker = ChangedContext()
    bridge = TsfSpeechTipBridge(broker)
    assert not asyncio.run(bridge.begin_or_revise("job", "draft"))
    assert not bridge.can_fallback_to_foreground("job")
    assert bridge.take_failed_termination_rollback("job")
    assert [f.operation for f in broker.frames] == [Operation.QUERY_CONTEXT]


def test_query_accepted_but_editor_changed_before_begin(enable_bridge):
    broker = ReconnectingBroker()
    broker.responses[int(Operation.BEGIN)] = [Status.NO_CONTEXT]
    bridge = TsfSpeechTipBridge(broker)
    assert not asyncio.run(bridge.begin_or_revise("task", "draft"))
    assert not bridge.can_fallback_to_foreground("task")
    assert not bridge.owns_task("task")
    assert [f.operation for f in broker.frames] == [
        Operation.QUERY_CONTEXT,
        Operation.BEGIN,
    ]


@pytest.mark.parametrize("switch", [True, False])
def test_pending_hello_only_reacquires_original_target(
    enable_bridge, monkeypatch, switch
):
    class StartingBroker(ReconnectingBroker):
        client_count = 0

        async def acquire(self, frame, timeout):
            if not self.client_count:
                return None
            return await super().acquire(frame, timeout)

    broker = StartingBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert not await bridge.begin_or_revise("task", "early")
        assert bridge.can_fallback_to_foreground("task")
        broker.client_count = 1
        if switch:
            monkeypatch.setattr(
                "src.tsf_ipc.bridge._foreground_target",
                lambda: _InputTarget(222, 10, 14),
            )
        assert bridge.can_fallback_to_foreground("task") is not switch
        assert await bridge.begin_or_revise("task", "late") is not switch
        assert bool(broker.frames) is not switch
        bridge.release_input_target("task")
        assert not bridge._pending_targets

    asyncio.run(exercise())


def test_terminal_cleanup_does_not_recreate_task_records(enable_bridge):
    broker = ReconnectingBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        for index in range(100):
            task = str(index)
            assert await bridge.begin_or_revise(task, "draft")
            termination = Frame(
                Operation.COMPOSITION_TERMINATED,
                broker.frames[-1].session_id,
                revision=2,
                status=Status.APPLIED if index % 2 else Status.EDIT_SESSION_FAILED,
            )
            if index % 3:
                broker.emit_event(termination)
            bridge.release_input_target(task)
            broker.emit_event(termination)
            assert bridge._state is None
        assert not bridge._rollback_confirmed_tasks
        assert not bridge._rollback_failed_tasks
        assert not bridge._input_targets

    asyncio.run(exercise())


def test_bridge_exposes_broker_lifecycle(enable_bridge):
    class LifecycleBroker(FakeBroker):
        async def wait_for_lifecycle(self):
            raise RuntimeError("accept stopped")

    bridge = TsfSpeechTipBridge(LifecycleBroker())

    async def exercise():
        with pytest.raises(RuntimeError, match="accept stopped"):
            await bridge.wait_until_stopped()

    asyncio.run(exercise())


def test_native_diagnostic_without_level_defaults_to_debug(enable_bridge, caplog):
    broker = FakeBroker()
    TsfSpeechTipBridge(broker)
    payload = json.dumps(
        {
            "event": "tsf.pipe.connected",
            "message": "Native TIP connected to the core TSF pipe",
            "run_id": "native-run",
            "event_id": "native-event",
        }
    )

    with caplog.at_level(logging.DEBUG, logger="capswriter.tsf.bridge"):
        broker.emit_event(
            Frame(Operation.NATIVE_DIAGNOSTIC, uuid.uuid4(), 0, text=payload)
        )

    record = next(
        item for item in caplog.records if item.message == "原生 TSF 输入法已连接到后端"
    )
    assert record.levelno == logging.DEBUG


def test_applied_request_is_hidden_from_info_and_available_at_trace(
    enable_bridge, caplog
):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    secret_text = "不应出现在默认日志中的正文"

    with caplog.at_level(logging.INFO, logger="capswriter.tsf.bridge"):
        assert asyncio.run(bridge.begin_or_revise("task-log", secret_text)) is True

    assert not any(
        record.message.startswith("TSF request op=") for record in caplog.records
    )

    caplog.clear()
    with caplog.at_level(TRACE_LEVEL, logger="capswriter.tsf.bridge"):
        assert asyncio.run(bridge.begin_or_revise("task-log", secret_text)) is True

    request_records = [
        record
        for record in caplog.records
        if record.message.startswith("TSF request op=")
    ]
    assert len(request_records) == 1
    assert request_records[0].levelno == TRACE_LEVEL
    assert f"chars={len(secret_text)}" in request_records[0].message
    assert any(
        record.levelno == TRACE_LEVEL
        and record.message.startswith("TSF request payload op=revise")
        for record in caplog.records
    )


def test_stop_tracking_failure_is_debug_only(enable_bridge, caplog):
    bridge = TsfSpeechTipBridge(FakeBroker(default_status=None))

    with caplog.at_level(logging.DEBUG, logger="capswriter.tsf.bridge"):
        asyncio.run(
            bridge._request_applied(  # noqa: SLF001 - verify request log policy
                Frame(Operation.STOP_TRACKING, uuid.uuid4(), 1)
            )
        )

    record = next(
        item
        for item in caplog.records
        if item.message.startswith("TSF request op=stop_tracking")
    )
    assert record.levelno == logging.DEBUG


def test_live_range_event_is_diagnostic_only(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    asyncio.run(bridge.begin_or_revise("task-1", "原文"))
    asyncio.run(bridge.commit("task-1", "最终原文"))
    session_id = bridge.take_committed_session_id("task-1")
    assert session_id is not None

    broker.emit_event(
        Frame(Operation.TRACKED_TEXT_CHANGED, uuid.UUID(session_id), 4, "用户改文")
    )

    assert bridge.get_tracked_text(session_id) == "最终原文"
    assert updates == []


def test_stable_snapshot_reconciles_and_updates_history(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        await bridge.begin_or_revise("task-1", "你好，测试。")
        await bridge.commit("task-1", "你好，测试。")
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("前文\n", "你好，测试。", "\n后文"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("前文\n您", "好，测试。", "\n后文"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.4)
        return session_id

    session_id = asyncio.run(exercise())

    assert updates == [(session_id, "您好，测试。")]
    assert bridge.get_tracked_text(session_id) == "您好，测试。"


def test_consecutive_stable_snapshots_advance_incremental_range(
    enable_bridge, monkeypatch
):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        await bridge.begin_or_revise("task-1", "第一版。")
        await bridge.commit("task-1", "第一版。")
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        snapshots = [
            ("前文\n", "第一版。", "\n后文", TrackingSnapshotKind.BASELINE),
            ("前文\n", "第二版完全不同。", "\n后文", TrackingSnapshotKind.CURRENT),
        ]
        for prefix, selection, suffix, kind in snapshots:
            broker.emit_event(
                Frame(
                    Operation.TRACKING_SNAPSHOT,
                    uuid.UUID(session_id),
                    3,
                    encode_context_snapshot(prefix, selection, suffix),
                    kind,
                )
            )
        await asyncio.sleep(0.4)
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("前文\n", "最终内容。", "\n后文"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.4)
        return session_id

    session_id = asyncio.run(exercise())

    assert updates == [
        (session_id, "第二版完全不同。"),
        (session_id, "最终内容。"),
    ]


def test_low_confidence_native_drift_does_not_update_history(
    enable_bridge, monkeypatch, caplog
):
    broker = FakeBroker(process_name="Obsidian.exe")
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )
    committed = (
        "如果已经有了明确的判断，则后续的步骤可以跳过，直接生成 "
        "Verdict 为 `EXCLUDE` 的 `.review.json` 文件。"
    )
    drifted = (
        "nite Decisive 的。\n\n"
        "- 在 SUT 的内部，发生了一次不对称的资源消耗。\n"
        "- 该 SUT 产生了一个可能存在风险的输出。\n\n"
        "由此，我们给出本评估关心的三类安全问题的定义。\n\n"
        "#### 第一类：MEMORY SAFETY\n\n" + "无关正文" * 80
    )[:367]

    async def exercise():
        await bridge.begin_or_revise("task-drift", committed)
        await bridge.commit("task-drift", committed)
        session_id = bridge.take_committed_session_id("task-drift")
        assert session_id is not None
        baseline_prefix = "前" * 1024
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot(baseline_prefix, committed, "稳定后文"),
                TrackingSnapshotKind.BASELINE,
            )
        )

        def propose_drift(_tracker, current):
            result = ReconciledText(
                text=drifted,
                alignment_score=0.519,
                start=1024,
                end=1024 + len(drifted),
                source="native",
                left_anchor_score=0.91,
                right_anchor_score=0.88,
                text_score=0.04,
                mapped_interval=(1024, 1024 + len(committed)),
                native_interval=(1024, 1024 + len(drifted)),
            )
            return TrackingProposal(result=result, next_snapshot=current)

        monkeypatch.setattr(
            "src.tsf_ipc.text_reconciler.IncrementalTextTracker.propose",
            propose_drift,
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot(baseline_prefix, drifted, "另一段后文"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        bridge._flush_tracking_snapshot(session_id)
        return session_id

    with caplog.at_level(logging.DEBUG, logger="capswriter.tsf.bridge"):
        session_id = asyncio.run(exercise())

    assert updates == []
    assert bridge.get_tracked_text(session_id) is None
    rejected = [
        record
        for record in caplog.records
        if getattr(record, "diagnostic_event", None)
        == "tsf.tracking_candidate_rejected"
    ]
    assert len(rejected) == 1
    assert rejected[0].diagnostic_fields == {
        "session_id": session_id[:8],
        "reason": "content_discontinuity",
        "source": "native",
        "previous_chars": len(committed),
        "candidate_chars": len(drifted),
        "alignment_score": 0.519,
        "text_score": 0.04,
        "left_anchor_score": 0.91,
        "right_anchor_score": 0.88,
        "mapped_native_start_delta": 0,
        "mapped_native_end_delta": len(drifted) - len(committed),
        "consecutive_rejections": 0,
    }


def test_one_reconciliation_rejection_can_recover(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )
    original_propose = IncrementalTextTracker.propose
    proposal_calls = 0

    def reject_once(tracker, current):
        nonlocal proposal_calls
        proposal_calls += 1
        if proposal_calls == 1:
            return None
        return original_propose(tracker, current)

    monkeypatch.setattr(IncrementalTextTracker, "propose", reject_once)

    async def exercise():
        committed = "原始内容。"
        await bridge.begin_or_revise("task-recover", committed)
        await bridge.commit("task-recover", committed)
        session_id = bridge.take_committed_session_id("task-recover")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("固定前文\n", committed, "\n固定后文"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("无关前文\n", committed, "\n无关后文"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        bridge._flush_tracking_snapshot(session_id)
        assert bridge.get_tracked_text(session_id) == committed
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                5,
                encode_context_snapshot("固定前文\n", "用户修改。", "\n固定后文"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        bridge._flush_tracking_snapshot(session_id)
        return session_id

    session_id = asyncio.run(exercise())

    assert updates == [(session_id, "用户修改。")]
    assert bridge.get_tracked_text(session_id) == "用户修改。"


def test_two_reconciliation_rejections_stop_tracking(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )
    monkeypatch.setattr(IncrementalTextTracker, "propose", lambda _self, _current: None)

    async def exercise():
        committed = "原始内容。"
        await bridge.begin_or_revise("task-reject", committed)
        await bridge.commit("task-reject", committed)
        session_id = bridge.take_committed_session_id("task-reject")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("固定前文\n", committed, "\n固定后文"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        for revision, prefix, suffix in (
            (4, "无关前文一\n", "\n无关后文一"),
            (5, "无关前文二\n", "\n无关后文二"),
        ):
            broker.emit_event(
                Frame(
                    Operation.TRACKING_SNAPSHOT,
                    uuid.UUID(session_id),
                    revision,
                    encode_context_snapshot(prefix, committed, suffix),
                    TrackingSnapshotKind.CURRENT,
                )
            )
            bridge._flush_tracking_snapshot(session_id)
        return session_id

    session_id = asyncio.run(exercise())

    assert updates == []
    assert bridge.get_tracked_text(session_id) is None


def test_whole_rewrite_with_one_strong_anchor_updates_history(
    enable_bridge, monkeypatch
):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        committed = "这是旧句子。"
        corrected = "完全重新组织后的新表达。"
        await bridge.begin_or_revise("task-rewrite", committed)
        await bridge.commit("task-rewrite", committed)
        session_id = bridge.take_committed_session_id("task-rewrite")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("", committed, "\n稳定后文"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("", corrected, "\n稳定后文"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        bridge._flush_tracking_snapshot(session_id)
        return session_id, corrected

    session_id, corrected = asyncio.run(exercise())

    assert updates == [(session_id, corrected)]
    assert bridge.get_tracked_text(session_id) == corrected


def test_tracking_diagnostic_is_logged_at_trace(enable_bridge, caplog):
    broker = FakeBroker()
    TsfSpeechTipBridge(broker)
    session_id = uuid.uuid4()

    with caplog.at_level(TRACE_LEVEL, logger="capswriter.tsf.bridge"):
        broker.emit_event(
            Frame(
                Operation.TRACKING_DIAGNOSTIC,
                session_id,
                3,
                "end_edit unchanged chars=4",
                Status.APPLIED,
            )
        )

    assert "end_edit unchanged chars=4" in caplog.text
    assert session_id.hex[:8] in caplog.text
    assert any(
        record.levelno == TRACE_LEVEL and "end_edit unchanged chars=4" in record.message
        for record in caplog.records
    )


def test_new_task_rejects_late_event_from_previous_session(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    asyncio.run(bridge.begin_or_revise("task-1", "第一条"))
    asyncio.run(bridge.commit("task-1", "第一条"))
    old_session = bridge.take_committed_session_id("task-1")
    assert old_session is not None
    asyncio.run(bridge.begin_or_revise("task-2", "第二条"))

    broker.emit_event(
        Frame(Operation.TRACKED_TEXT_CHANGED, uuid.UUID(old_session), 10, "第二条")
    )

    assert updates == []
    assert bridge.get_tracked_text(old_session) is None


def test_empty_snapshot_stops_tracking_without_marking_history_deleted(
    enable_bridge, monkeypatch
):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        await bridge.begin_or_revise("task-1", "第一条")
        await bridge.commit("task-1", "第一条")
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("", "第一条", "\n"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("", "", "\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                5,
                encode_context_snapshot("", "下一条", "\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.4)
        return session_id

    session_id = asyncio.run(exercise())

    assert updates == []
    assert bridge.get_tracked_text(session_id) is None


def test_empty_snapshot_during_commit_does_not_reactivate_tracking(enable_bridge):
    class EmptyDuringCommitBroker(FakeBroker):
        async def request(
            self,
            frame,
            timeout,
            *,
            client_handle=None,
            client_kind=None,
        ):
            reply = await super().request(
                frame,
                timeout,
                client_handle=client_handle,
                client_kind=client_kind,
            )
            if frame.operation == int(Operation.COMMIT):
                self.emit_event(
                    Frame(
                        Operation.TRACKING_SNAPSHOT,
                        frame.session_id,
                        frame.revision,
                        encode_context_snapshot("", "第一条", "\n"),
                        TrackingSnapshotKind.BASELINE,
                    )
                )
                self.emit_event(
                    Frame(
                        Operation.TRACKING_SNAPSHOT,
                        frame.session_id,
                        frame.revision + 1,
                        encode_context_snapshot("", "", "\n"),
                        TrackingSnapshotKind.CURRENT,
                    )
                )
            return reply

    bridge = TsfSpeechTipBridge(EmptyDuringCommitBroker())

    async def exercise():
        await bridge.begin_or_revise("task-1", "第一条")
        assert await bridge.commit("task-1", "第一条") is True
        return bridge.take_committed_session_id("task-1")

    session_id = asyncio.run(exercise())

    assert session_id is not None
    assert bridge.get_tracked_text(session_id) is None


def test_unanchored_unrelated_replacement_stops_previous_session(
    enable_bridge, monkeypatch
):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        original = "我刚刚启用了它，但是没看到日志。"
        await bridge.begin_or_revise("task-1", original)
        await bridge.commit("task-1", original)
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("", original, "\n\n"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("", "这是下一条完全无关的输入。", "\n\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.4)
        return session_id

    session_id = asyncio.run(exercise())

    assert updates == []
    assert bridge.get_tracked_text(session_id) is None


def test_unanchored_local_edit_still_updates_history(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        original = "没看到上游请求当中有负载相关的信息。"
        corrected = "没看到上游请求当中有附带相关的信息。"
        await bridge.begin_or_revise("task-1", original)
        await bridge.commit("task-1", original)
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("", original, "\n\n"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("", corrected, "\n\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.4)
        return session_id, corrected

    session_id, corrected = asyncio.run(exercise())

    assert updates == [(session_id, corrected)]
    assert bridge.get_tracked_text(session_id) == corrected


def test_obsidian_tail_replacement_requests_one_physical_rebase(
    enable_bridge, monkeypatch
):
    broker = FakeBroker(process_name="Obsidian.exe")
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        original = "请在 `src` 下完成复查。"
        physical_original = "请在 \ufffc\ufffcsrc\ufffc\ufffc 下完成复查。"
        corrected = "请在 `src` 下完成筛选。"
        physical_corrected = "请在 \ufffc\ufffcsrc\ufffc\ufffc 下完成筛选。"
        await bridge.begin_or_revise("task-1", original)
        await bridge.commit("task-1", original)
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("前文\n", physical_original, "\n"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                5,
                encode_context_snapshot(
                    "前文\n", "请在 \ufffc\ufffcsrc\ufffc\ufffc 下完成", "筛选。\n"
                ),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.45)
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                5,
                encode_context_snapshot("前文\n", physical_corrected, "\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.45)
        return session_id, corrected, physical_corrected

    session_id, corrected, physical_corrected = asyncio.run(exercise())
    rebases = [
        frame for frame in broker.frames if frame.operation == Operation.TRACKING_REBASE
    ]

    assert updates[-1] == (session_id, corrected)
    assert [(frame.revision, frame.text) for frame in rebases] == [
        (5, physical_corrected)
    ]


def test_rebase_confirmation_advances_selection_and_terminal_replacement_updates_once(
    enable_bridge, monkeypatch
):
    broker = FakeBroker(process_name="Obsidian.exe")
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        original = "这是一次测试。"
        replacement_body = "这是一次尝试"
        replacement_final = f"{replacement_body}。"
        await bridge.begin_or_revise("task-1", original)
        await bridge.commit("task-1", original)
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("前文\n", original, "\n"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("前文\n", "这是一次", "尝试，\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.45)
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("前文\n", replacement_body, "，\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.45)
        tracking = bridge._tracking
        assert tracking is not None and tracking.session_id == session_id
        tracker = tracking.tracker
        assert tracker is not None
        assert tracker.snapshot.selection_end - tracker.snapshot.selection_start == len(
            replacement_body
        )
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                5,
                encode_context_snapshot("前文\n", replacement_final, "\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        await asyncio.sleep(0.45)
        return session_id, replacement_body, replacement_final

    session_id, replacement_body, replacement_final = asyncio.run(exercise())
    rebases = [
        frame for frame in broker.frames if frame.operation == Operation.TRACKING_REBASE
    ]

    assert updates[-2:] == [
        (session_id, replacement_body),
        (session_id, replacement_final),
    ]
    assert len(rebases) == 1


def test_tracking_lifetime_expiry_rejects_late_snapshot(enable_bridge, monkeypatch):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)
    updates = []
    now = [10.0]
    monkeypatch.setattr("src.tsf_ipc.bridge.time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "src.polish.history.update_finalized_text",
        lambda session_id, text: updates.append((session_id, text)) or True,
    )

    async def exercise():
        await bridge.begin_or_revise("task-1", "原始内容")
        await bridge.commit("task-1", "原始内容")
        session_id = bridge.take_committed_session_id("task-1")
        assert session_id is not None
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                3,
                encode_context_snapshot("", "原始内容", "\n"),
                TrackingSnapshotKind.BASELINE,
            )
        )
        now[0] = 131.0
        broker.emit_event(
            Frame(
                Operation.TRACKING_SNAPSHOT,
                uuid.UUID(session_id),
                4,
                encode_context_snapshot("", "原始内容已修改", "\n"),
                TrackingSnapshotKind.CURRENT,
            )
        )
        return session_id

    session_id = asyncio.run(exercise())

    assert updates == []
    assert bridge.get_tracked_text(session_id) is None


def test_bridge_queries_context_from_actual_applied_host(enable_bridge, caplog):
    broker = FakeBroker(
        process_id=4321,
        process_name="ChatGPT.exe",
        response_text=encode_context_snapshot("前文😀", "选中", "后文"),
    )
    bridge = TsfSpeechTipBridge(broker)

    with caplog.at_level(TRACE_LEVEL, logger="capswriter.tsf.bridge"):
        snapshot = asyncio.run(bridge.query_context())

    assert snapshot is not None
    assert snapshot.text == "前文😀选中后文"
    assert snapshot.caret_offset == len("前文😀选中")
    assert snapshot.selection_start == len("前文😀")
    assert snapshot.selection_end == len("前文😀选中")
    assert snapshot.process_id == 4321
    assert snapshot.process_name == "ChatGPT.exe"
    assert [frame.operation for frame in broker.frames] == [Operation.QUERY_CONTEXT]
    assert "TSF context decoded process=ChatGPT.exe pid=4321 chars=7" in caplog.text
    assert "caret=5 selection_start=3 selection_end=5" in caplog.text
    assert "text='前文😀选中后文'" in caplog.text


def test_bridge_rejects_invalid_context_payload(enable_bridge):
    bridge = TsfSpeechTipBridge(FakeBroker(response_text="invalid"))

    assert asyncio.run(bridge.query_context()) is None


def test_bridge_queries_symbol_context_only_from_vscode_companion(enable_bridge):
    snapshot_id = uuid.uuid4()
    broker = FakeBroker(
        response_text=json.dumps(
            {
                "snapshot": snapshot_id.hex,
                "active_uri": "vscode-remote://ssh/project/main.py",
                "visible_uris": ["vscode-remote://ssh/project/main.py"],
            }
        )
    )
    bridge = TsfSpeechTipBridge(broker)

    context = asyncio.run(bridge.query_workspace_symbol_context())

    assert context is not None
    assert context.snapshot_id == snapshot_id
    assert broker.client_kinds == ["vscode-companion/1"]
    assert [frame.operation for frame in broker.frames] == [
        Operation.QUERY_WORKSPACE_SYMBOL_CONTEXT
    ]
    assert broker.frames[0].status == 0


def test_bridge_collects_symbol_context_from_every_vscode_companion(
    enable_bridge, monkeypatch
):
    snapshot_ids = (uuid.uuid4(), uuid.uuid4())

    class MultiWorkspaceBroker(FakeBroker):
        async def request_all(self, frame, _timeout, *, client_kind=None):
            self.frames.append(frame)
            self.client_kinds.append(client_kind)
            return tuple(
                BrokerReply(
                    Frame(
                        int(Operation.ACK_FLAG) | int(frame.operation),
                        frame.session_id,
                        frame.revision,
                        text=json.dumps({"snapshot": snapshot_id.hex}),
                        status=Status.APPLIED,
                    ),
                    client_handle=index,
                    client_kind="vscode-companion/1",
                )
                for index, snapshot_id in enumerate(snapshot_ids, start=1)
            )

    broker = MultiWorkspaceBroker()
    bridge = TsfSpeechTipBridge(broker)
    monkeypatch.setattr(bridge, "_context_timeout", lambda: 0.25)

    contexts = asyncio.run(
        bridge.query_workspace_symbol_contexts("register validator controller tools")
    )

    assert tuple(context.snapshot_id for context in contexts) == snapshot_ids
    assert broker.client_kinds == ["vscode-companion/1"]
    assert [frame.operation for frame in broker.frames] == [
        Operation.QUERY_WORKSPACE_SYMBOL_CONTEXT
    ]
    assert broker.frames[0].text == "register validator controller tools"
    assert broker.frames[0].status == 215


def test_bridge_commits_unsolicited_workspace_symbol_batches():
    WORKSPACE_SYMBOL_CACHE.clear()
    broker = FakeBroker()
    TsfSpeechTipBridge(broker)
    snapshot_id = uuid.uuid4()

    broker.emit_event(
        Frame(
            Operation.WORKSPACE_SYMBOL_BATCH,
            snapshot_id,
            0,
            json.dumps([["run_low_level_round", 6, "file:///main.py"]]),
        )
    )
    broker.emit_event(
        Frame(
            Operation.WORKSPACE_SYMBOL_COMMIT,
            snapshot_id,
            1,
            json.dumps({"batches": 1, "symbols": 1}),
        )
    )

    matches = WORKSPACE_SYMBOL_CACHE.retrieve(
        "run low level round",
        WorkspaceSymbolContext(snapshot_id),
    )
    assert matches[0].symbols == ("run_low_level_round",)
    WORKSPACE_SYMBOL_CACHE.clear()


def test_context_query_waits_for_first_foreground_tip_connection(enable_bridge):
    class DelayedBroker(FakeBroker):
        client_count = 0

        async def wait_for_client(self, _timeout):
            self.client_count = 1
            return True

    broker = DelayedBroker(response_text=encode_context_snapshot("前文", "", "后文"))
    bridge = TsfSpeechTipBridge(broker)

    snapshot = asyncio.run(bridge.query_context())

    assert snapshot is not None
    assert snapshot.text == "前文后文"


def test_chatgpt_single_line_polishing_keeps_streaming(enable_bridge):
    broker = FakeBroker(process_name="ChatGPT.exe")
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "原文") is True
        assert (
            await bridge.begin_or_revise(
                "task-1", "单行润色", CompositionStyle.POLISHING
            )
            is True
        )

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.REVISE,
    ]


def test_chatgpt_multiline_revision_cancels_before_sending_it(enable_bridge):
    broker = FakeBroker(process_name="ChatGPT.exe")
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "原文") is True
        assert (
            await bridge.begin_or_revise(
                "task-1", "第一段\n第二段", CompositionStyle.POLISHING
            )
            is False
        )
        assert bridge.owns_task("task-1") is False

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.CANCEL,
    ]


@pytest.mark.parametrize(
    "other",
    [
        _InputTarget(1234, 11, 20),
        _InputTarget(1234, 10, 21),
        _InputTarget(4567, 10, 20),
        None,
    ],
)
def test_deferred_preview_keeps_original_target(enable_bridge, monkeypatch, other):
    broker = FakeBroker(process_name="ChatGPT.exe")
    bridge = TsfSpeechTipBridge(broker)
    original = _InputTarget(1234, 10, 20)
    monkeypatch.setattr("src.tsf_ipc.bridge._foreground_target", lambda: original)

    async def exercise():
        assert await bridge.begin_or_revise("task", "原文")
        assert not await bridge.begin_or_revise("task", "第一段\n第二段")
        assert bridge.can_fallback_to_foreground("task")
        monkeypatch.setattr("src.tsf_ipc.bridge._foreground_target", lambda: other)
        assert not await bridge.begin_or_revise("task", "下一次更新")
        assert not bridge.can_fallback_to_foreground("task")
        assert bridge.can_fallback_to_foreground("unbound")
        bridge.release_input_target("task")
        assert bridge.can_fallback_to_foreground("task")

    asyncio.run(exercise())
    assert [f.operation for f in broker.frames] == [Operation.BEGIN, Operation.CANCEL]


@pytest.mark.parametrize("before", [None, _InputTarget(1234, 10, 19)])
def test_unverifiable_begin_disallows_fallback(enable_bridge, monkeypatch, before):
    bridge = TsfSpeechTipBridge(FakeBroker())
    after = _InputTarget(1234, 10, 20)
    targets = iter([before, after])
    monkeypatch.setattr(
        "src.tsf_ipc.bridge._foreground_target", lambda: next(targets, after)
    )

    async def exercise():
        assert await bridge.begin_or_revise("task", "原文")
        assert await bridge.cancel("task")
        assert not bridge.can_fallback_to_foreground("task")

    asyncio.run(exercise())


def test_chatgpt_failed_preemptive_cancel_blocks_revisions_and_commit(enable_bridge):
    broker = FakeBroker(
        responses={
            Operation.CANCEL: [Status.EDIT_SESSION_FAILED, Status.APPLIED],
        },
        process_name="ChatGPT.exe",
    )
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "原文") is True
        assert await bridge.begin_or_revise("task-1", "第一段\n第二段") is False
        assert bridge.owns_task("task-1") is True
        assert await bridge.begin_or_revise("task-1", "后续单行 token") is False
        assert await bridge.commit("task-1", "最终\n文本") is False
        assert await bridge.cancel("task-1") is True

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.CANCEL,
        Operation.CANCEL,
    ]


def test_chatgpt_multiline_final_commit_defers_to_confirmed_cancel(enable_bridge):
    broker = FakeBroker(process_name="ChatGPT.exe")
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "原文") is True
        assert await bridge.commit("task-1", "最终\n文本") is False
        assert bridge.owns_task("task-1") is True
        assert await bridge.cancel("task-1") is True

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.CANCEL,
    ]


def test_bridge_keeps_legacy_path_when_foreground_tip_does_not_ack(enable_bridge):
    broker = FakeBroker(Status.IGNORED_NOT_FOREGROUND)
    bridge = TsfSpeechTipBridge(broker)

    assert asyncio.run(bridge.begin_or_revise("task-1", "第一版")) is False
    assert bridge.owns_task("task-1") is False
    assert asyncio.run(bridge.begin_or_revise("task-1", "第二版")) is False
    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.CANCEL,
    ]


def test_bridge_cancels_previous_composition_before_new_task(enable_bridge):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "旧任务") is True
        assert await bridge.begin_or_revise("task-2", "新任务") is True

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.CANCEL,
        Operation.BEGIN,
    ]
    assert broker.frames[0].session_id != broker.frames[2].session_id


def test_bridge_waits_for_every_revision_and_commit_in_order(enable_bridge):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "第一版") is True
        assert await bridge.begin_or_revise("task-1", "第二版") is True
        assert await bridge.commit("task-1", "最终版") is True
        assert bridge.owns_task("task-1") is False

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.REVISE,
        Operation.REVISE,
        Operation.COMMIT,
    ]
    assert [frame.revision for frame in broker.frames] == [1, 2, 3, 4]


@pytest.mark.parametrize(
    "response",
    [Status.EDIT_SESSION_FAILED, None, ConnectionError("TIP disconnected")],
)
def test_failed_final_revision_does_not_send_commit_or_release_state(
    enable_bridge, response
):
    broker = FakeBroker(responses={Operation.REVISE: [response]})
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "草稿") is True
        assert await bridge.commit("task-1", "最终版") is False
        assert bridge.owns_task("task-1") is True

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.REVISE,
    ]


def test_failed_streaming_revision_keeps_composition_ownership(enable_bridge):
    broker = FakeBroker(responses={Operation.REVISE: [Status.EDIT_SESSION_FAILED]})
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "第一版") is True
        assert await bridge.begin_or_revise("task-1", "第二版") is False
        assert bridge.owns_task("task-1") is True

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "response",
    [Status.INACTIVE_SESSION, None, ConnectionError("TIP disconnected")],
)
def test_failed_commit_keeps_state_available_for_recovery(enable_bridge, response):
    broker = FakeBroker(responses={Operation.COMMIT: [response]})
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "草稿") is True
        assert await bridge.commit("task-1", "最终版") is False
        assert bridge.owns_task("task-1") is True

    asyncio.run(exercise())

    assert [frame.operation for frame in broker.frames] == [
        Operation.BEGIN,
        Operation.REVISE,
        Operation.COMMIT,
    ]


def test_cancel_only_releases_state_after_applied_ack(enable_bridge):
    broker = FakeBroker(
        responses={
            Operation.CANCEL: [Status.EDIT_SESSION_FAILED, Status.APPLIED],
        }
    )
    bridge = TsfSpeechTipBridge(broker)

    async def exercise():
        assert await bridge.begin_or_revise("task-1", "草稿") is True
        assert await bridge.cancel("task-1") is False
        assert bridge.owns_task("task-1") is True
        assert await bridge.cancel("task-1") is True
        assert bridge.owns_task("task-1") is False

    asyncio.run(exercise())

    assert [frame.revision for frame in broker.frames] == [1, 2, 3]


def test_external_termination_releases_ownership_after_confirmed_rollback(
    enable_bridge,
):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)

    assert asyncio.run(bridge.begin_or_revise("task-1", "未完成原文")) is True
    begin = broker.frames[0]
    broker.emit_event(
        Frame(
            Operation.COMPOSITION_TERMINATED,
            begin.session_id,
            begin.revision,
            status=Status.APPLIED,
        )
    )

    assert bridge.owns_task("task-1") is False
    assert bridge.take_confirmed_termination_rollback("task-1") is True
    assert bridge.take_confirmed_termination_rollback("task-1") is False


def test_external_termination_does_not_allow_fallback_when_rollback_failed(
    enable_bridge,
):
    broker = FakeBroker()
    bridge = TsfSpeechTipBridge(broker)

    assert asyncio.run(bridge.begin_or_revise("task-1", "未完成原文")) is True
    begin = broker.frames[0]
    broker.emit_event(
        Frame(
            Operation.COMPOSITION_TERMINATED,
            begin.session_id,
            begin.revision,
            status=Status.EDIT_SESSION_FAILED,
        )
    )

    assert bridge.owns_task("task-1") is False
    assert bridge.take_confirmed_termination_rollback("task-1") is False
    assert bridge.take_failed_termination_rollback("task-1") is True
    assert bridge.take_failed_termination_rollback("task-1") is False


def test_chatgpt_does_not_trust_applied_external_termination_rollback(
    enable_bridge,
):
    broker = FakeBroker(process_name="ChatGPT.exe")
    bridge = TsfSpeechTipBridge(broker)

    assert asyncio.run(bridge.begin_or_revise("task-1", "未完成原文")) is True
    begin = broker.frames[0]
    broker.emit_event(
        Frame(
            Operation.COMPOSITION_TERMINATED,
            begin.session_id,
            begin.revision,
            status=Status.APPLIED,
        )
    )

    assert bridge.owns_task("task-1") is False
    assert bridge.take_confirmed_termination_rollback("task-1") is False
    assert bridge.take_failed_termination_rollback("task-1") is True
