import asyncio
import inspect
import logging
import platform
import queue
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode

from src.polish.active_textbox_state import ActiveTextBoxState
from src.tsf_ipc.protocol import Frame, Operation, Status, encode_frame
from src.tsf_ipc.windows_pipe import (
    GENERIC_READ,
    GENERIC_WRITE,
    INVALID_HANDLE_VALUE,
    OPEN_EXISTING,
    PIPE_UNLIMITED_INSTANCES,
    BrokerReply,
    WindowsNamedPipeBroker,
    _PipeClient,
)

pytestmark = pytest.mark.skipif(
    platform.system() != "Windows", reason="Windows named pipes are required"
)


async def _wait_for_outgoing(client: _PipeClient):
    for _ in range(100):
        if not client.outgoing.empty():
            return client.outgoing.get_nowait()
        await asyncio.sleep(0.01)
    raise AssertionError("timed out waiting for queued pipe frame")


def test_pipe_server_does_not_cap_loaded_tip_clients_at_sixteen():
    assert PIPE_UNLIMITED_INSTANCES == 255


def test_reused_os_handle_cannot_receive_old_connection_requests():
    async def exercise():
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        old = _PipeClient(123, connection_id=next(broker._connection_ids))
        new = _PipeClient(123, connection_id=next(broker._connection_ids))
        broker._clients = {new.connection_id: new}
        assert not broker.has_client(old.connection_id)
        assert broker.has_client(new.connection_id)
        request = Frame(Operation.CANCEL, uuid.uuid4(), 2)
        assert (
            await broker.request(request, 0.01, client_handle=old.connection_id) is None
        )
        assert new.outgoing.empty()

        task = asyncio.create_task(
            broker.request(request, 1, client_handle=new.connection_id)
        )
        await _wait_for_outgoing(new)
        broker._resolve_ack(
            new.connection_id,
            Frame(
                int(Operation.ACK_FLAG) | int(Operation.CANCEL),
                request.session_id,
                request.revision,
                status=Status.APPLIED,
            ),
        )
        reply = await task
        assert reply is not None
        assert reply.client_handle == new.connection_id

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["commit_timeout", "cancel_timeout", "inactive"])
def test_uncertain_terminal_edit_recovers_on_same_window(monkeypatch, failure):
    from src.pipeline import recv_result as pipeline
    from src.tsf_ipc.bridge import TsfSpeechTipBridge, _InputTarget

    monkeypatch.setattr("src.tsf_ipc.bridge.Config.tsf_speech_tip_enabled", True)
    monkeypatch.setattr(
        "src.tsf_ipc.bridge._foreground_target", lambda: _InputTarget(222, 10, 11)
    )

    async def paste(*args, **kwargs):
        pytest.fail("an unconfirmed terminal edit must never authorize fallback")

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        old = _PipeClient(123, process_id=222, connection_id=1)
        background = _PipeClient(234, process_id=333, connection_id=2)
        broker._clients = {1: old, 2: background}
        bridge = TsfSpeechTipBridge(broker)
        monkeypatch.setattr(bridge, "_ack_timeout", lambda: 0.15)

        def ack(client, frame, status=Status.APPLIED):
            broker._resolve_ack(
                client.connection_id,
                Frame(
                    int(Operation.ACK_FLAG) | int(frame.operation),
                    frame.session_id,
                    frame.revision,
                    status=status,
                ),
            )

        async def begin(client, task_id):
            task = asyncio.create_task(bridge.begin_or_revise(task_id, "draft"))
            for op in (Operation.QUERY_CONTEXT, Operation.BEGIN):
                frame, _, _ = await _wait_for_outgoing(client)
                assert frame.operation == op
                ack(client, frame)
            assert await task

        await begin(old, "old")
        result = asyncio.create_task(
            pipeline._deliver_final(
                bridge, DictationTask("old", RecordingMode.POLISH), "final"
            )
        )
        revise, _, _ = await _wait_for_outgoing(old)
        assert revise.operation == Operation.REVISE
        commit = failure == "commit_timeout"
        ack(old, revise, Status.APPLIED if commit else Status.EDIT_SESSION_FAILED)
        terminal, _, _ = await _wait_for_outgoing(old)
        assert terminal.operation == (Operation.COMMIT if commit else Operation.CANCEL)
        if failure == "inactive":
            ack(old, terminal, Status.INACTIVE_SESSION)
        assert await result is pipeline.DeliveryOutcome.SUPPRESSED
        assert not broker.has_client(1) and broker.has_client(2)
        assert not bridge.owns_task("old")
        assert bridge._acquisition_uncertain
        bridge.release_input_target("old")

        # The host reconnects on the same OS handle. A delayed success from
        # the old connection cannot change the new session's outcome.
        new = _PipeClient(123, process_id=222, connection_id=3)
        broker._clients[3] = new
        if failure != "inactive":
            ack(old, terminal)
        await begin(new, "next")
        assert bridge.owns_task("next")
        assert not bridge._acquisition_uncertain
        assert not broker._pending

    asyncio.run(exercise())


def test_accept_lifecycle_preserves_thread_failure():
    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        broker._lifecycle_future = broker._loop.create_future()
        error = RuntimeError("accept failed")

        broker._notify_lifecycle_exit(error)

        with pytest.raises(RuntimeError, match="accept failed"):
            await broker.wait_for_lifecycle()

    asyncio.run(exercise())


def test_tsf_transport_uses_event_waits_with_bounded_background_recovery():
    broker_source = inspect.getsource(WindowsNamedPipeBroker)
    native_source = (
        Path(__file__).parents[1]
        / "native"
        / "tsf_speech_tip"
        / "src"
        / "speech_tip.cpp"
    ).read_text(encoding="utf-8")

    assert "PeekNamedPipe" not in broker_source
    assert "wait(0.01)" not in broker_source
    assert "WaitForMultipleObjects" in broker_source
    assert "PeekNamedPipe" not in native_source
    assert "constexpr DWORD kBackgroundRecoveryPollMs = 1000;" in native_source
    assert "WaitForPipeWake(kBackgroundRecoveryPollMs);" in native_source
    assert "WaitForPipeWake(INFINITE);" not in native_source
    assert "kConnectedPollMs" not in native_source
    assert "SetWinEventHook" in native_source
    assert "FILE_FLAG_OVERLAPPED" in native_source


def test_windows_pipe_request_ack_round_trip():
    pipe_name = rf"\\.\pipe\CapsWriter.TsfSpeechTip.test.{uuid.uuid4().hex}"

    async def exercise() -> None:
        broker = WindowsNamedPipeBroker(pipe_name)
        assert broker.start(asyncio.get_running_loop()) is True
        helper = Path(__file__).parent / "helpers" / "tsf_pipe_client.py"
        client = subprocess.Popen([sys.executable, str(helper), pipe_name])
        try:
            for _ in range(200):
                if broker.client_count:
                    break
                await asyncio.sleep(0.01)
            assert broker.client_count == 1
            context_request = Frame(Operation.QUERY_CONTEXT, uuid.uuid4(), 1)
            context_response = await broker.request(context_request, timeout=1.0)
            assert context_response is not None
            assert context_response.frame.text.startswith("CWCTX1\n")
            request = Frame(Operation.BEGIN, uuid.uuid4(), 1, "管道端到端")
            response = await broker.request(request, timeout=1.0)
            assert response is not None
            assert response.frame.session_id == request.session_id
            assert response.frame.revision == request.revision
            assert response.frame.status == Status.APPLIED
            assert response.process_id == 1234
        finally:
            client.wait(timeout=2.0)
            broker.stop()
        assert client.returncode == 0

    asyncio.run(exercise())


def test_bridge_recovers_after_real_pipe_client_exit(monkeypatch):
    from src.tsf_ipc.bridge import TsfSpeechTipBridge, _InputTarget

    monkeypatch.setattr(
        "src.tsf_ipc.bridge._foreground_target", lambda: _InputTarget(1234, 10, 11)
    )

    monkeypatch.setattr(
        "src.tsf_ipc.bridge.Config.tsf_speech_tip_enabled", True, raising=False
    )
    pipe_name = rf"\\.\pipe\CapsWriter.TsfSpeechTip.test.{uuid.uuid4().hex}"

    async def exercise():
        broker = WindowsNamedPipeBroker(pipe_name)
        bridge = TsfSpeechTipBridge(broker)
        assert bridge.start(asyncio.get_running_loop())
        clients = []
        helper = Path(__file__).parent / "helpers" / "tsf_pipe_client.py"
        try:
            previous_connection = 0
            for task_id in ("old", "new"):
                client = subprocess.Popen(
                    [sys.executable, str(helper), pipe_name, "--exit-on-ping"]
                )
                clients.append(client)
                assert await broker.wait_for_client(2)
                assert await bridge.begin_or_revise(task_id, "draft")
                state = bridge._state
                assert state is not None
                assert state.client_handle > previous_connection
                previous_connection = state.client_handle
                await broker.request(
                    Frame(Operation.PING, uuid.uuid4(), 1),
                    1,
                    client_handle=state.client_handle,
                )
                assert await asyncio.to_thread(client.wait, timeout=2) == 0
                for _ in range(200):
                    if broker.client_count == 0:
                        break
                    await asyncio.sleep(0.01)
                assert broker.client_count == 0
            assert not bridge.owns_task("new")
            assert bridge.take_failed_termination_rollback("old")
            assert bridge.take_failed_termination_rollback("new")
        finally:
            for client in clients:
                if client.poll() is None:
                    client.kill()
                    client.wait(timeout=2)
            bridge.stop()

    asyncio.run(exercise())


def test_stop_between_pipe_creation_and_accept(monkeypatch):
    async def exercise():
        broker = WindowsNamedPipeBroker(
            rf"\\.\pipe\CapsWriter.TsfSpeechTip.test.{uuid.uuid4().hex}"
        )
        configure = broker._configure_winapi

        def configure_with_stop():
            configure()
            connect = broker._kernel32.ConnectNamedPipe

            def connect_after_stop(handle, overlapped):
                broker._stop.set()
                return connect(handle, overlapped)

            monkeypatch.setattr(
                broker._kernel32, "ConnectNamedPipe", connect_after_stop
            )

        monkeypatch.setattr(broker, "_configure_winapi", configure_with_stop)
        assert broker.start(asyncio.get_running_loop())
        thread = broker._accept_thread
        assert thread is not None
        try:
            thread.join(timeout=0.75)
            assert not thread.is_alive()
        finally:
            broker.stop()

    asyncio.run(exercise())


def test_idle_pipe_client_shutdown_is_event_driven():
    pipe_name = rf"\\.\pipe\CapsWriter.TsfSpeechTip.test.{uuid.uuid4().hex}"

    async def exercise() -> None:
        broker = WindowsNamedPipeBroker(pipe_name)
        assert broker.start(asyncio.get_running_loop()) is True
        helper = Path(__file__).parent / "helpers" / "tsf_pipe_client.py"
        client = subprocess.Popen(
            [sys.executable, str(helper), pipe_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(200):
                if broker.client_count:
                    break
                await asyncio.sleep(0.01)
            assert broker.client_count == 1

            started = time.monotonic()
            broker.stop()
            assert time.monotonic() - started < 0.75
            client.wait(timeout=2.0)
        finally:
            if client.poll() is None:
                client.kill()
                client.wait(timeout=2.0)

    asyncio.run(exercise())


@pytest.mark.parametrize("stall", ["hello", "payload", "write", "invalid"])
def test_handshake_and_outbound_deadlines(monkeypatch, stall):
    monkeypatch.setattr("src.tsf_ipc.windows_pipe.HELLO_TIMEOUT", 0.35)
    pipe_name = rf"\\.\pipe\CapsWriter.TsfSpeechTip.test.{uuid.uuid4().hex}"

    async def exercise():
        broker = WindowsNamedPipeBroker(pipe_name)
        assert broker.start(asyncio.get_running_loop())
        handle = broker._kernel32.CreateFileW(
            pipe_name, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None
        )
        assert handle != INVALID_HANDLE_VALUE
        try:
            for _ in range(100):
                with broker._clients_lock:
                    waiting = list(broker._handshaking.values())
                if waiting:
                    break
                await asyncio.sleep(0.005)
            assert len(waiting) == 1
            client = waiting[0]
            assert broker.client_count == 0 and not broker.client_snapshots
            assert broker.broadcast(Frame(Operation.PING, uuid.uuid4())) == 0
            hello = encode_frame(
                Frame(
                    Operation.HELLO,
                    uuid.UUID(int=0),
                    text="vscode-companion/1",
                    status=0 if stall == "invalid" else 1234,
                )
            )
            if stall != "hello":
                data = hello[:-2] if stall == "payload" else hello
                assert broker._write_all(handle, data)
            if stall == "write":
                assert await broker.wait_for_client(1)
                assert broker.client_snapshots[0]["client_kind"] == "vscode-companion/1"
                # No reader. The frame cannot fit in the 64 KiB pipe buffer.
                frame = Frame(Operation.BEGIN, uuid.uuid4(), 1, "x" * 300_000)
                assert await broker.request(frame, 0.15) is None
            assert client.service_thread is not None
            await asyncio.to_thread(client.service_thread.join, 1.5)
            assert not client.service_thread.is_alive()
            assert not broker._handshaking and not broker.client_count
            assert not broker._pending
        finally:
            broker._kernel32.CloseHandle(handle)
            broker.stop()

    asyncio.run(exercise())


def test_outbound_expiry_and_byte_budget(monkeypatch):
    monkeypatch.setattr("src.tsf_ipc.windows_pipe.MAX_QUEUED_BYTES", 10)
    broker = WindowsNamedPipeBroker("unused")
    client = _PipeClient(1)
    frame = Frame(Operation.COMMIT, uuid.uuid4(), 2)
    broker._enqueue_frame(client, frame, b"123456", deadline=time.monotonic() - 1)
    with pytest.raises(queue.Full):
        broker._enqueue_frame(client, frame, b"12345")
    # No Win32 API is configured. Any attempted write would raise.
    assert not broker._flush_outgoing(client, 0)
    assert client.queued_bytes == 0


@pytest.mark.parametrize("operation", [Operation.BEGIN, Operation.CANCEL])
def test_cancelled_mutation_cannot_be_flushed_later(operation):
    async def exercise():
        broker = WindowsNamedPipeBroker("unused")
        client = _PipeClient(1)
        broker._clients[1] = client
        frame = Frame(
            operation, uuid.uuid4(), 1, "draft" if operation == Operation.BEGIN else ""
        )
        request = asyncio.create_task(broker.request(frame, 2, client_handle=1))
        await asyncio.sleep(0)
        assert not client.outgoing.empty()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not broker.has_client(1)
        assert not broker._flush_outgoing(client, 0)

    asyncio.run(exercise())


def test_disconnected_client_cannot_wake_reused_event_handle():
    broker = WindowsNamedPipeBroker("unused")
    stale = _PipeClient(123, connection_id=1, outgoing_event=77)
    broker._clients[2] = _PipeClient(123, connection_id=2, outgoing_event=77)
    assert not broker._enqueue_frame(stale, Frame(Operation.PING, uuid.uuid4()), b"abc")
    assert broker._clients[2].outgoing.empty()


def test_outgoing_queue_coalesces_unsent_full_text_revisions():
    broker = WindowsNamedPipeBroker("unused")
    client = _PipeClient(1)
    session_id = uuid.uuid4()

    for revision in range(1, 301):
        frame = Frame(Operation.REVISE, session_id, revision, f"full text {revision}")
        broker._enqueue_frame(client, frame, b"encoded", coalesce_revisions=True)
    commit = Frame(Operation.COMMIT, session_id, 301)
    broker._enqueue_frame(client, commit, b"commit")

    first = client.outgoing.get_nowait()
    second = client.outgoing.get_nowait()
    assert first is not None and first[0].revision == 300
    assert second is not None and second[0].operation == Operation.COMMIT
    assert client.outgoing.empty()


def test_request_queue_preserves_revisions_that_require_individual_acks():
    broker = WindowsNamedPipeBroker("unused")
    client = _PipeClient(1)
    session_id = uuid.uuid4()

    for revision in range(1, 4):
        frame = Frame(Operation.REVISE, session_id, revision, f"text {revision}")
        broker._enqueue_frame(client, frame, b"encoded")

    queued_revisions = []
    for _ in range(3):
        queued = client.outgoing.get_nowait()
        assert queued is not None
        queued_revisions.append(queued[0].revision)
    assert queued_revisions == [1, 2, 3]


def test_request_without_clients_returns_immediately():
    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        request = Frame(Operation.COMMIT, uuid.uuid4(), 3)
        assert await broker.request(request, timeout=1.0) is None

    asyncio.run(exercise())


def test_request_all_queries_each_matching_client_concurrently(monkeypatch):
    broker = WindowsNamedPipeBroker("unused")
    broker._clients = {
        1: _PipeClient(1, client_kind="vscode-companion/1"),
        2: _PipeClient(2, client_kind="vscode-companion/1"),
        3: _PipeClient(3, client_kind="tsf"),
    }
    requested_handles = []

    async def fake_request(frame, _timeout, *, client_handle=None, client_kind=None):
        requested_handles.append(client_handle)
        await asyncio.sleep(0)
        return BrokerReply(
            Frame(
                int(Operation.ACK_FLAG) | int(frame.operation),
                frame.session_id,
                frame.revision,
                status=Status.APPLIED,
            ),
            client_handle=client_handle or 0,
        )

    monkeypatch.setattr(broker, "request", fake_request)
    frame = Frame(Operation.QUERY_WORKSPACE_SYMBOL_CONTEXT, uuid.uuid4(), 1)

    replies = asyncio.run(
        broker.request_all(frame, 0.1, client_kind="vscode-companion/1")
    )

    assert requested_handles == [1, 2]
    assert [reply.client_handle for reply in replies] == [1, 2]


def test_acquire_prefers_vscode_companion_for_focused_monaco(monkeypatch, caplog):
    monkeypatch.setattr(
        "src.tsf_ipc.windows_pipe.get_active_textbox_state",
        lambda: ActiveTextBoxState(
            source="uia",
            process_name="Code.exe",
            control_type="editor",
            control_class_name="native-edit-context",
            has_keyboard_focus=True,
        ),
    )

    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        native = _PipeClient(1, client_kind="tsf")
        companion = _PipeClient(
            2,
            process_id=222,
            process_name="Code.exe",
            client_kind="vscode-companion/1",
        )
        broker._clients = {1: native, 2: companion}
        request = Frame(Operation.QUERY_CONTEXT, uuid.uuid4(), 1)

        response_task = asyncio.create_task(broker.acquire(request, timeout=1.0))
        queued = await _wait_for_outgoing(companion)
        assert native.outgoing.empty()
        assert queued is not None and queued[0] == request

        broker._resolve_ack(
            companion.handle,
            Frame(
                int(Operation.ACK_FLAG) | int(Operation.QUERY_CONTEXT),
                request.session_id,
                request.revision,
                text="CWCTX1\n0\n0\n2\n",
                status=Status.APPLIED,
            ),
        )
        response = await response_task
        assert response is not None
        assert response.client_handle == companion.handle
        assert response.client_kind == "vscode-companion/1"

    with caplog.at_level(logging.INFO, logger="capswriter.tsf.pipe"):
        asyncio.run(exercise())

    assert (
        "前台进程为 Code.exe，检测到 Monaco，使用 VS Code Companion 输入"
        in caplog.messages
    )


def test_acquire_skips_vscode_companion_for_sidebar_input(monkeypatch, caplog):
    monkeypatch.setattr(
        "src.tsf_ipc.windows_pipe.get_active_textbox_state",
        lambda: ActiveTextBoxState(
            source="uia",
            process_name="Code.exe",
            control_type="edit",
            control_class_name="ProseMirror ProseMirror-focused",
            has_keyboard_focus=True,
        ),
    )

    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        native = _PipeClient(1, client_kind="tsf")
        companion = _PipeClient(2, client_kind="vscode-companion/1")
        broker._clients = {1: native, 2: companion}
        request = Frame(Operation.QUERY_CONTEXT, uuid.uuid4(), 1)

        response_task = asyncio.create_task(broker.acquire(request, timeout=1.0))
        queued = await _wait_for_outgoing(native)
        assert companion.outgoing.empty()
        assert queued is not None and queued[0] == request

        broker._resolve_ack(
            native.handle,
            Frame(
                int(Operation.ACK_FLAG) | int(Operation.QUERY_CONTEXT),
                request.session_id,
                request.revision,
                text="CWCTX1\n0\n0\n2\n",
                status=Status.APPLIED,
            ),
        )
        response = await response_task
        assert response is not None
        assert response.client_handle == native.handle
        assert response.client_kind == "tsf"

    with caplog.at_level(logging.INFO, logger="capswriter.tsf.pipe"):
        asyncio.run(exercise())

    assert "前台进程为 Code.exe，未检测到 Monaco，使用原生 TSF 输入" in caplog.messages


def test_vscode_route_logs_once_per_input_task(caplog):
    broker = WindowsNamedPipeBroker("unused")

    with caplog.at_level(logging.DEBUG, logger="capswriter.tsf.pipe"):
        broker._log_vscode_route("native")
        broker._log_vscode_route("companion")
        broker.reset_vscode_route_log()
        broker._log_vscode_route("native")
        broker._log_vscode_route("native")

    assert [record.levelno for record in caplog.records] == [
        logging.INFO,
        logging.DEBUG,
        logging.INFO,
        logging.DEBUG,
    ]


def test_negative_ack_waits_for_possible_applied_ack_from_another_client():
    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        first = _PipeClient(1, process_id=111, process_name="Background.exe")
        second = _PipeClient(2, process_id=222, process_name="ChatGPT.exe")
        broker._clients = {1: first, 2: second}
        request = Frame(Operation.REVISE, uuid.uuid4(), 7, "最终文本")
        response_task = asyncio.create_task(broker.request(request, timeout=1.0))
        await asyncio.sleep(0)

        broker._resolve_ack(
            1,
            Frame(
                int(Operation.ACK_FLAG) | int(Operation.REVISE),
                request.session_id,
                request.revision,
                status=Status.INACTIVE_SESSION,
            ),
        )
        await asyncio.sleep(0)
        assert response_task.done() is False

        applied = Frame(
            int(Operation.ACK_FLAG) | int(Operation.REVISE),
            request.session_id,
            request.revision,
            status=Status.APPLIED,
        )
        broker._resolve_ack(2, applied)
        response = await response_task
        assert response is not None
        assert response.frame == applied
        assert response.process_id == 222
        assert response.process_name == "ChatGPT.exe"

    asyncio.run(exercise())


def test_request_returns_negative_after_every_target_client_rejects():
    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        broker._clients = {1: _PipeClient(1), 2: _PipeClient(2)}
        request = Frame(Operation.CANCEL, uuid.uuid4(), 9)
        response_task = asyncio.create_task(broker.request(request, timeout=1.0))
        await asyncio.sleep(0)

        for handle, status in (
            (1, Status.INACTIVE_SESSION),
            (2, Status.EDIT_SESSION_FAILED),
        ):
            broker._resolve_ack(
                handle,
                Frame(
                    int(Operation.ACK_FLAG) | int(Operation.CANCEL),
                    request.session_id,
                    request.revision,
                    status=status,
                ),
            )
        response = await response_task
        assert response is not None
        assert response.frame.status == Status.EDIT_SESSION_FAILED

    asyncio.run(exercise())


@pytest.mark.parametrize("unsafe_first", [True, False])
@pytest.mark.parametrize(
    "safe_status", [Status.IGNORED_NOT_FOREGROUND, Status.NO_CONTEXT]
)
def test_background_rejection_cannot_hide_foreground_recovery(
    unsafe_first, safe_status
):
    async def exercise():
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        broker._clients = {1: _PipeClient(1), 2: _PipeClient(2)}
        frame = Frame(Operation.QUERY_CONTEXT, uuid.uuid4(), 1)
        task = asyncio.create_task(broker.request(frame, 1))
        await asyncio.sleep(0)
        responses = [(1, Status.EDIT_SESSION_TIMEOUT), (2, safe_status)]
        if not unsafe_first:
            responses.reverse()
        for connection, status in responses:
            broker._resolve_ack(
                connection,
                Frame(
                    int(Operation.ACK_FLAG) | int(Operation.QUERY_CONTEXT),
                    frame.session_id,
                    frame.revision,
                    status=status,
                ),
            )
        reply = await task
        assert reply is not None
        assert reply.frame.status == Status.EDIT_SESSION_TIMEOUT
        assert reply.client_handle == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("foreground_disconnect", [False, True])
def test_multi_client_recovery_failure_suppresses_final_delivery(
    monkeypatch, foreground_disconnect
):
    from src.pipeline import recv_result as pipeline
    from src.tsf_ipc.bridge import TsfSpeechTipBridge

    monkeypatch.setattr("src.tsf_ipc.bridge.Config.tsf_speech_tip_enabled", True)

    async def paste(_text):
        pytest.fail("background refusal must not authorize unsafe final paste")

    monkeypatch.setattr(pipeline, "type_result", paste)

    async def exercise():
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        foreground = _PipeClient(1)
        background = _PipeClient(2)
        broker._clients = {1: foreground, 2: background}
        bridge = TsfSpeechTipBridge(broker)
        bridge._acquisition_uncertain = True
        task = asyncio.create_task(bridge.begin_or_revise("new", "draft"))
        frame, _, _ = await _wait_for_outgoing(foreground)
        for connection, status in (
            (1, Status.EDIT_SESSION_TIMEOUT),
            (2, Status.IGNORED_NOT_FOREGROUND),
        ):
            if connection == 1 and foreground_disconnect:
                broker._clients.pop(1)
                broker._resolve_disconnect(1)
                continue
            broker._resolve_ack(
                connection,
                Frame(
                    int(Operation.ACK_FLAG) | int(Operation.QUERY_CONTEXT),
                    frame.session_id,
                    frame.revision,
                    status=status,
                ),
            )
        assert not await task
        assert bridge._acquisition_uncertain
        assert await pipeline._deliver_final(
            bridge, DictationTask("new", RecordingMode.POLISH), "final"
        ) is (pipeline.DeliveryOutcome.SUPPRESSED)

    asyncio.run(exercise())


@pytest.mark.parametrize("remaining_applied", [False, True])
def test_unconfirmed_disconnect_cannot_be_overridden_by_safe_rejection(
    remaining_applied,
):
    async def exercise():
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        broker._clients = {1: _PipeClient(1), 2: _PipeClient(2)}
        request = Frame(Operation.QUERY_CONTEXT, uuid.uuid4(), 1)
        task = asyncio.create_task(broker.request(request, 1))
        await asyncio.sleep(0)
        broker._clients.pop(1)
        broker._resolve_disconnect(1)
        broker._resolve_ack(
            2,
            Frame(
                int(Operation.ACK_FLAG) | int(Operation.QUERY_CONTEXT),
                request.session_id,
                request.revision,
                status=Status.APPLIED
                if remaining_applied
                else Status.IGNORED_NOT_FOREGROUND,
            ),
        )
        reply = await task
        if remaining_applied:
            assert reply is not None and reply.frame.status == Status.APPLIED
        else:
            assert reply is None

    asyncio.run(exercise())


def test_request_returns_none_when_all_target_clients_disconnect():
    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        broker._clients = {1: _PipeClient(1)}
        request = Frame(Operation.COMMIT, uuid.uuid4(), 4)
        response_task = asyncio.create_task(broker.request(request, timeout=1.0))
        await asyncio.sleep(0)
        broker._resolve_disconnect(1)
        assert await response_task is None

    asyncio.run(exercise())


def test_request_times_out_when_connected_client_does_not_ack():
    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        broker._clients = {1: _PipeClient(1)}
        request = Frame(Operation.REVISE, uuid.uuid4(), 2, "等待确认")
        assert await broker.request(request, timeout=0.01) is None

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("operation", "status"),
    [
        (Operation.COMPOSITION_TERMINATED, Status.APPLIED),
        (Operation.EDIT_SESSION_WATCHDOG, Status.EDIT_SESSION_TIMEOUT),
    ],
)
def test_unsolicited_tip_event_is_dispatched_on_event_loop(operation, status):
    async def exercise() -> None:
        broker = WindowsNamedPipeBroker("unused")
        broker._loop = asyncio.get_running_loop()
        received = []
        delivered = asyncio.Event()

        def receive(frame):
            received.append(frame)
            delivered.set()

        broker.set_event_handler(receive)
        frame = Frame(
            operation,
            uuid.uuid4(),
            7,
            status=status,
        )
        broker._dispatch_event(frame)
        await asyncio.wait_for(delivered.wait(), timeout=1.0)
        assert received == [frame]

    asyncio.run(exercise())
