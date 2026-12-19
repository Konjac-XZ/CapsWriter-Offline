from __future__ import annotations

import asyncio
import ctypes
import itertools
import logging
import platform
import queue
import threading
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Callable

from src.infra.runtime_logging import trace
from src.polish.active_textbox_state import (
    ActiveTextBoxState,
    get_active_textbox_state,
)

from .protocol import (
    HEADER,
    SAFE_CONTEXT_REJECTIONS,
    Frame,
    Operation,
    Status,
    decode_frame,
    decode_header,
    encode_frame,
)

PIPE_NAME = r"\\.\pipe\CapsWriter.TsfSpeechTip.v1"
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
ERROR_PIPE_CONNECTED = 535
ERROR_IO_PENDING = 997
FILE_FLAG_OVERLAPPED = 0x40000000
WAIT_OBJECT_0 = 0
WAIT_FAILED = 0xFFFFFFFF
INFINITE = 0xFFFFFFFF
HELLO_TIMEOUT = 2.0
WRITE_TIMEOUT = 2.0
MAX_QUEUED_BYTES = 8 * 1024 * 1024
PIPE_UNLIMITED_INSTANCES = 255
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
OPEN_EXISTING = 3
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
SDDL_REVISION_1 = 1

_LOGGER = logging.getLogger("capswriter.tsf.pipe")
_VSCODE_COMPANION_KIND = "vscode-companion/1"


def _remaining_ms(deadline: float | None) -> int:
    if deadline is None:
        return INFINITE
    return max(0, int((deadline - time.monotonic()) * 1000))


def _is_vscode_monaco_editor(state: ActiveTextBoxState | None) -> bool:
    return bool(
        state is not None
        and state.source == "uia"
        and (state.process_name or "").casefold() == "code.exe"
        and (state.control_type or "").casefold() == "editor"
        and (state.control_class_name or "").casefold() == "native-edit-context"
        and state.has_keyboard_focus is True
        and state.is_password is not True
    )


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]


class TOKEN_USER_STRUCT(ctypes.Structure):
    _fields_ = [("User", SID_AND_ATTRIBUTES)]


class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


@dataclass(slots=True)
class _PipeClient:
    handle: int
    connection_id: int = 0
    process_id: int = 0
    process_name: str | None = None
    client_kind: str = "tsf"
    outgoing: queue.Queue[tuple[Frame, bytes, float]] = field(
        default_factory=lambda: queue.Queue(maxsize=256)
    )
    queue_lock: threading.Lock = field(default_factory=threading.Lock)
    queued_bytes: int = 0
    closing: threading.Event = field(default_factory=threading.Event)
    outgoing_event: int = 0
    stop_event: int = 0
    service_thread: threading.Thread | None = None

    def __post_init__(self) -> None:
        # Explicit ids are allocated by the accept loop. Keep hand-built clients
        # usable in transport tests without requiring a real Windows HANDLE.
        if not self.connection_id:
            self.connection_id = self.handle


@dataclass(slots=True)
class _PendingRequest:
    future: asyncio.Future[BrokerReply | None]
    client_handles: set[int]
    last_negative_ack: BrokerReply | None = None
    unconfirmed_disconnect: bool = False


@dataclass(frozen=True, slots=True)
class BrokerReply:
    frame: Frame
    process_id: int = 0
    process_name: str | None = None
    client_handle: int = 0
    client_kind: str = "tsf"


class WindowsNamedPipeBroker:
    """Same-user, local-only named-pipe server used by all in-process TIP clients."""

    def __init__(self, pipe_name: str = PIPE_NAME) -> None:
        self.pipe_name = pipe_name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._startup_error: Exception | None = None
        self._accept_thread: threading.Thread | None = None
        self._accept_lock = threading.Lock()
        self._pending_accept: int | None = None
        self._clients: dict[int, _PipeClient] = {}
        self._handshaking: dict[int, _PipeClient] = {}
        # Public client_handle values are connection ids, never reusable OS
        # HANDLEs. Keep the sequence across stop/start of this broker instance.
        self._connection_ids = itertools.count(1)
        self._clients_lock = threading.Lock()
        self._pending: dict[tuple[uuid.UUID, int, int], list[_PendingRequest]] = {}
        self._pending_lock = threading.Lock()
        self._event_handler: Callable[[Frame], None] | None = None
        self._client_event: asyncio.Event | None = None
        self._lifecycle_future: asyncio.Future[None] | None = None
        self._lifecycle_error: BaseException | None = None
        self._lifecycle_notified = threading.Event()
        self._vscode_route_logged = False

    @property
    def client_count(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    def has_client(self, client_handle: int) -> bool:
        """Whether this exact connection is still registered."""
        with self._clients_lock:
            return client_handle in self._clients

    @property
    def client_snapshots(self) -> tuple[dict[str, object], ...]:
        with self._clients_lock:
            snapshots: list[dict[str, object]] = []
            for client in self._clients.values():
                snapshots.append(
                    {
                        "process_id": client.process_id,
                        "process_name": client.process_name or "unknown",
                        "client_kind": client.client_kind,
                    }
                )
            return tuple(snapshots)

    @property
    def is_running(self) -> bool:
        return bool(self._accept_thread and self._accept_thread.is_alive())

    @property
    def startup_error(self) -> Exception | None:
        return self._startup_error

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> bool:
        if platform.system() != "Windows":
            return False
        if self._accept_thread is not None and self._accept_thread.is_alive():
            return True
        self._loop = loop or asyncio.get_running_loop()
        self._lifecycle_future = self._loop.create_future()
        self._lifecycle_error = None
        self._lifecycle_notified.clear()
        self._client_event = asyncio.Event()
        if self.client_count:
            self._client_event.set()
        self._stop.clear()
        self._ready.clear()
        self._startup_error = None
        self._configure_winapi()
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="capswriter-tsf-pipe-accept",
            daemon=True,
        )
        self._accept_thread.start()
        self._ready.wait(timeout=0.5)
        return self._ready.is_set() and self._startup_error is None

    async def wait_for_lifecycle(self) -> None:
        """Wait until the accept thread exits, then preserve its failure cause."""
        future = self._lifecycle_future
        if future is None:
            raise RuntimeError("TSF named-pipe broker has not been started")
        await asyncio.shield(future)
        if self._lifecycle_error is not None:
            raise self._lifecycle_error

    def set_event_handler(self, handler: Callable[[Frame], None] | None) -> None:
        """Receive unsolicited lifecycle events on the broker event loop."""
        self._event_handler = handler

    def stop(self) -> None:
        self._stop.set()
        # A synthetic connection can miss the gap between two pipe instances.
        # Cancel only the pending accept while its handle is still owned here.
        with self._accept_lock:
            if self._pending_accept is not None:
                self._kernel32.CancelIoEx(self._pending_accept, None)
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=1.0)
            if not self._accept_thread.is_alive():
                self._accept_thread = None
        with self._clients_lock:
            clients = [*self._clients.values(), *self._handshaking.values()]
        for client in clients:
            self._remove_client(client.connection_id)
        for client in clients:
            if client.service_thread is not None:
                client.service_thread.join(timeout=1.0)
        self._fail_pending(RuntimeError("TSF named-pipe broker stopped"))

    async def wait_for_client(self, timeout: float) -> bool:
        if self.client_count:
            return True
        event = self._client_event
        if event is None:
            return False
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            return False
        return self.client_count > 0

    async def request(
        self,
        frame: Frame,
        timeout: float,
        *,
        client_handle: int | None = None,
        client_kind: str | None = None,
    ) -> BrokerReply | None:
        loop = self._loop or asyncio.get_running_loop()
        deadline = time.monotonic() + timeout
        key = (frame.session_id, frame.revision, int(frame.operation))
        future: asyncio.Future[BrokerReply | None] = loop.create_future()
        encoded = encode_frame(frame)
        with self._clients_lock:
            clients = [
                client
                for client in self._clients.values()
                if (client_handle is None or client.connection_id == client_handle)
                and (client_kind is None or client.client_kind == client_kind)
            ]
            if not clients:
                return None
            pending = _PendingRequest(
                future=future,
                client_handles={client.connection_id for client in clients},
            )
            with self._pending_lock:
                self._pending.setdefault(key, []).append(pending)
        sent = 0
        for client in clients:
            try:
                if self._enqueue_frame(client, frame, encoded, deadline=deadline):
                    sent += 1
            except queue.Full:
                self._remove_client(client.connection_id)
        if sent == 0:
            self._remove_pending(key, pending)
            return None
        try:
            reply = await asyncio.wait_for(future, timeout=deadline - time.monotonic())
            if (
                client_handle is not None
                and frame.operation == Operation.CANCEL
                and reply is not None
                and reply.frame.status != Status.APPLIED
            ):
                # INACTIVE_SESSION can mean COMMIT already succeeded. Do not
                # infer rollback or retry the same dead session indefinitely.
                # Reconnection runs the TIP's composition recovery barrier.
                self._remove_client(client_handle)
            return reply
        except asyncio.CancelledError:
            if frame.operation in (
                Operation.BEGIN,
                Operation.REVISE,
                Operation.COMMIT,
                Operation.CANCEL,
            ):
                # The caller withdrew a mutation. Closing the pinned connection
                # prevents it from draining later without an owner.
                for client in clients:
                    self._remove_client(client.connection_id)
            raise
        except TimeoutError:
            # BEGIN/REVISE can still be rolled back by a higher revision.
            # After a terminal mutation the host may have ended the session
            # already, leaving no way to obtain a definitive rollback ACK.
            if client_handle is not None and frame.operation in (
                Operation.COMMIT,
                Operation.CANCEL,
            ):
                self._remove_client(client_handle)
            return None
        finally:
            self._remove_pending(key, pending)

    async def request_all(
        self,
        frame: Frame,
        timeout: float,
        *,
        client_kind: str | None = None,
    ) -> tuple[BrokerReply, ...]:
        """Request every matching client concurrently and retain all replies."""
        with self._clients_lock:
            handles = tuple(
                client.connection_id
                for client in self._clients.values()
                if client_kind is None or client.client_kind == client_kind
            )
        if not handles:
            return ()
        replies = await asyncio.gather(
            *(self.request(frame, timeout, client_handle=handle) for handle in handles)
        )
        return tuple(reply for reply in replies if reply is not None)

    async def acquire(self, frame: Frame, timeout: float) -> BrokerReply | None:
        """Use the companion only when UIA confirms the focused Monaco editor."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        with self._clients_lock:
            has_companion = any(
                client.client_kind == _VSCODE_COMPANION_KIND
                for client in self._clients.values()
            )
        if has_companion:
            try:
                state = await asyncio.wait_for(
                    asyncio.to_thread(get_active_textbox_state),
                    timeout=max(0.01, timeout / 2),
                )
            except TimeoutError:
                state = None
                trace(_LOGGER, "VS Code companion skipped reason=uia_timeout")
            except Exception as exc:  # noqa: BLE001 - native TSF remains available
                state = None
                trace(
                    _LOGGER,
                    "VS Code companion skipped reason=uia_error error=%s",
                    type(exc).__name__,
                )
            if _is_vscode_monaco_editor(state):
                remaining = max(0.01, timeout - (loop.time() - started))
                preferred = await self.request(
                    frame,
                    timeout=max(0.01, remaining / 2),
                    client_kind=_VSCODE_COMPANION_KIND,
                )
                if preferred is not None and preferred.frame.status == int(
                    Status.APPLIED
                ):
                    self._log_vscode_route(
                        "前台进程为 Code.exe，检测到 Monaco，使用 VS Code Companion 输入"
                    )
                    return preferred
                self._log_vscode_route(
                    "前台进程为 Code.exe，检测到 Monaco，但 Companion 不可用，改用原生 TSF 输入"
                )
            else:
                if (
                    state is not None
                    and (state.process_name or "").casefold() == "code.exe"
                ):
                    self._log_vscode_route(
                        "前台进程为 Code.exe，未检测到 Monaco，使用原生 TSF 输入"
                    )
                trace(
                    _LOGGER,
                    "VS Code companion skipped reason=focus_not_monaco class=%s type=%s",
                    state.control_class_name if state is not None else "unknown",
                    state.control_type if state is not None else "unknown",
                )
        remaining = max(0.01, timeout - (loop.time() - started))
        reply = await self.request(
            frame,
            timeout=remaining,
            client_kind="tsf",
        )
        if (
            not has_companion
            and reply is not None
            and (reply.process_name or "").casefold() == "code.exe"
        ):
            self._log_vscode_route(
                "前台进程为 Code.exe，Companion 未连接，无法判断是否为 Monaco，使用原生 TSF 输入"
            )
        return reply

    def _log_vscode_route(self, message: str) -> None:
        log = _LOGGER.debug if self._vscode_route_logged else _LOGGER.info
        self._vscode_route_logged = True
        log(message)

    def reset_vscode_route_log(self) -> None:
        self._vscode_route_logged = False

    def broadcast(self, frame: Frame) -> int:
        encoded = encode_frame(frame)
        with self._clients_lock:
            clients = list(self._clients.values())
        sent = 0
        for client in clients:
            try:
                if self._enqueue_frame(client, frame, encoded, coalesce_revisions=True):
                    sent += 1
            except queue.Full:
                self._remove_client(client.connection_id)
        return sent

    def _enqueue_frame(
        self,
        client: _PipeClient,
        frame: Frame,
        encoded: bytes,
        *,
        coalesce_revisions: bool = False,
        deadline: float | None = None,
    ) -> bool:
        expires = time.monotonic() + WRITE_TIMEOUT
        if deadline is not None:
            expires = min(expires, deadline)
        with client.queue_lock:
            if client.closing.is_set():
                return False
            retained: list[tuple[Frame, bytes, float]] = []
            if coalesce_revisions and frame.operation == int(Operation.REVISE):
                while True:
                    try:
                        queued = client.outgoing.get_nowait()
                    except queue.Empty:
                        break
                    if (
                        queued[0].operation == int(Operation.REVISE)
                        and queued[0].session_id == frame.session_id
                    ):
                        client.queued_bytes -= len(queued[1])
                        continue
                    retained.append(queued)
            for queued in retained:
                client.outgoing.put_nowait(queued)
            if client.queued_bytes + len(encoded) > MAX_QUEUED_BYTES:
                raise queue.Full
            client.outgoing.put_nowait((frame, encoded, expires))
            client.queued_bytes += len(encoded)
        if client.outgoing_event:
            with self._clients_lock:
                if self._clients.get(client.connection_id) is not client:
                    return False
                self._kernel32.SetEvent(client.outgoing_event)
        return True

    def _configure_winapi(self) -> None:
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._kernel32.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(SECURITY_ATTRIBUTES),
        ]
        self._kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
        self._kernel32.ConnectNamedPipe.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(OVERLAPPED),
        ]
        self._kernel32.ConnectNamedPipe.restype = wintypes.BOOL
        self._kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self._kernel32.CreateFileW.restype = wintypes.HANDLE
        self._kernel32.ReadFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self._kernel32.ReadFile.restype = wintypes.BOOL
        self._kernel32.WriteFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self._kernel32.WriteFile.restype = wintypes.BOOL
        self._kernel32.CreateEventW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        self._kernel32.CreateEventW.restype = wintypes.HANDLE
        self._kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        self._kernel32.SetEvent.restype = wintypes.BOOL
        self._kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
        self._kernel32.ResetEvent.restype = wintypes.BOOL
        self._kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel32.WaitForMultipleObjects.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        self._kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
        self._kernel32.GetOverlappedResult.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(OVERLAPPED),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
        ]
        self._kernel32.GetOverlappedResult.restype = wintypes.BOOL
        self._kernel32.CancelIoEx.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(OVERLAPPED),
        ]
        self._kernel32.CancelIoEx.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        self._kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        self._kernel32.LocalFree.restype = wintypes.HLOCAL
        self._advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        self._advapi32.OpenProcessToken.restype = wintypes.BOOL
        self._advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._advapi32.GetTokenInformation.restype = wintypes.BOOL
        self._advapi32.ConvertSidToStringSidW.argtypes = [
            wintypes.LPVOID,
            ctypes.POINTER(wintypes.LPWSTR),
        ]
        self._advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
            wintypes.BOOL
        )

    def _security_attributes(self) -> tuple[SECURITY_ATTRIBUTES, int]:
        token = wintypes.HANDLE()
        if not self._advapi32.OpenProcessToken(
            self._kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            needed = wintypes.DWORD()
            self._advapi32.GetTokenInformation(
                token, TOKEN_USER, None, 0, ctypes.byref(needed)
            )
            buf = ctypes.create_string_buffer(needed.value)
            if not self._advapi32.GetTokenInformation(
                token, TOKEN_USER, buf, needed, ctypes.byref(needed)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            token_user = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER_STRUCT)).contents
            sid_string = wintypes.LPWSTR()
            if not self._advapi32.ConvertSidToStringSidW(
                token_user.User.Sid, ctypes.byref(sid_string)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                sddl = f"D:P(A;;GA;;;{sid_string.value})"
            finally:
                self._kernel32.LocalFree(sid_string)
        finally:
            self._kernel32.CloseHandle(token)

        descriptor = wintypes.LPVOID()
        if not self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(descriptor), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        attributes = SECURITY_ATTRIBUTES(
            ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False
        )
        if descriptor.value is None:
            raise RuntimeError("Security descriptor conversion returned a null pointer")
        return attributes, int(descriptor.value)

    def _accept_loop(self) -> None:
        error: BaseException | None = None
        try:
            self._accept_loop_impl()
        except BaseException as exc:
            error = exc
            self._startup_error = exc if isinstance(exc, Exception) else None
            self._ready.set()
        finally:
            if error is None and not self._stop.is_set():
                error = self._startup_error or RuntimeError(
                    "TSF named-pipe accept thread exited unexpectedly"
                )
            if error is not None and not self._stop.is_set():
                _LOGGER.error("TSF 接收线程已停止", exc_info=error)
            self._notify_lifecycle_exit(error)

    def _accept_loop_impl(self) -> None:
        retry_delay = 0.1
        while not self._stop.is_set():
            try:
                attributes, descriptor = self._security_attributes()
                try:
                    handle = self._kernel32.CreateNamedPipeW(
                        self.pipe_name,
                        PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
                        PIPE_TYPE_BYTE
                        | PIPE_READMODE_BYTE
                        | PIPE_WAIT
                        | PIPE_REJECT_REMOTE_CLIENTS,
                        PIPE_UNLIMITED_INSTANCES,
                        64 * 1024,
                        64 * 1024,
                        0,
                        ctypes.byref(attributes),
                    )
                finally:
                    self._kernel32.LocalFree(descriptor)
                if handle == INVALID_HANDLE_VALUE:
                    error = ctypes.WinError(ctypes.get_last_error())
                    if not self._ready.is_set():
                        self._startup_error = error
                        self._ready.set()
                        return
                    self._startup_error = error
                    if self._stop.wait(retry_delay):
                        return
                    retry_delay = min(retry_delay * 2, 5.0)
                    continue
                self._ready.set()
                self._startup_error = None
                retry_delay = 0.1
                connect_event = self._kernel32.CreateEventW(None, True, False, None)
                if not connect_event:
                    self._kernel32.CloseHandle(handle)
                    raise ctypes.WinError(ctypes.get_last_error())
                connect_overlapped = OVERLAPPED()
                connect_overlapped.hEvent = connect_event
                connected = bool(
                    self._kernel32.ConnectNamedPipe(
                        handle, ctypes.byref(connect_overlapped)
                    )
                )
                if not connected:
                    connect_error = ctypes.get_last_error()
                    if connect_error == ERROR_IO_PENDING:
                        with self._accept_lock:
                            self._pending_accept = int(handle)
                            if self._stop.is_set():
                                self._kernel32.CancelIoEx(handle, None)
                        try:
                            connected = bool(
                                self._kernel32.GetOverlappedResult(
                                    handle,
                                    ctypes.byref(connect_overlapped),
                                    ctypes.byref(wintypes.DWORD()),
                                    True,
                                )
                            )
                        finally:
                            with self._accept_lock:
                                self._pending_accept = None
                    elif connect_error == ERROR_PIPE_CONNECTED:
                        connected = True
                self._kernel32.CloseHandle(connect_event)
                if not connected:
                    self._kernel32.CloseHandle(handle)
                    if self._stop.wait(retry_delay):
                        return
                    retry_delay = min(retry_delay * 2, 5.0)
                    continue
                if self._stop.is_set():
                    self._kernel32.CloseHandle(handle)
                    return
                outgoing_event = self._kernel32.CreateEventW(None, False, False, None)
                stop_event = self._kernel32.CreateEventW(None, True, False, None)
                if not outgoing_event or not stop_event:
                    if outgoing_event:
                        self._kernel32.CloseHandle(outgoing_event)
                    if stop_event:
                        self._kernel32.CloseHandle(stop_event)
                    self._kernel32.CloseHandle(handle)
                    raise ctypes.WinError(ctypes.get_last_error())
                client = _PipeClient(
                    int(handle),
                    connection_id=next(self._connection_ids),
                    outgoing_event=int(outgoing_event),
                    stop_event=int(stop_event),
                )
                service_thread = threading.Thread(
                    target=self._service_client,
                    args=(client,),
                    name=f"capswriter-tsf-pipe-{client.handle}",
                    daemon=True,
                )
                client.service_thread = service_thread
                with self._clients_lock:
                    self._handshaking[client.connection_id] = client
                try:
                    service_thread.start()
                except Exception:
                    self._remove_client(client.connection_id)
                    self._kernel32.CloseHandle(client.handle)
                    self._kernel32.CloseHandle(client.outgoing_event)
                    self._kernel32.CloseHandle(client.stop_event)
                    raise
            except Exception as exc:
                self._startup_error = exc
                self._ready.set()
                return

    def _service_client(self, client: _PipeClient) -> None:
        read_event = self._kernel32.CreateEventW(None, True, False, None)
        write_event = self._kernel32.CreateEventW(None, True, False, None)
        if not read_event or not write_event:
            if read_event:
                self._kernel32.CloseHandle(read_event)
            if write_event:
                self._kernel32.CloseHandle(write_event)
            self._remove_client(client.connection_id)
            self._kernel32.CloseHandle(client.handle)
            self._kernel32.CloseHandle(client.outgoing_event)
            self._kernel32.CloseHandle(client.stop_event)
            return
        try:
            deadline = time.monotonic() + HELLO_TIMEOUT
            while not self._stop.is_set() and not client.closing.is_set():
                # A continuous stream of synchronous reads never enters the
                # overlapped wait where the outgoing wake normally fires.
                if not client.outgoing.empty() and not self._flush_outgoing(
                    client, write_event
                ):
                    return
                header = self._read_exact_event(
                    client, HEADER.size, read_event, write_event, deadline
                )
                if header is None:
                    return
                _op, _session, _revision, text_size, _status = decode_header(header)
                if deadline is not None and (
                    _op != Operation.HELLO
                    or _session.int
                    or _revision
                    or not _status
                    or text_size > 128
                ):
                    return
                payload = self._read_exact_event(
                    client, text_size, read_event, write_event, deadline
                )
                if payload is None:
                    return
                frame = decode_frame(header, payload)
                if frame.operation == int(Operation.HELLO):
                    if deadline is None or frame.text not in (
                        "",
                        "tsf",
                        _VSCODE_COMPANION_KIND,
                    ):
                        return
                    client.process_id = int(frame.status)
                    client.process_name = self._safe_process_name(client.process_id)
                    client.client_kind = frame.text or "tsf"
                    with self._clients_lock:
                        if (
                            self._handshaking.pop(client.connection_id, None)
                            is not client
                        ):
                            return
                        self._clients[client.connection_id] = client
                    deadline = None
                    self._notify_client_change()
                    trace(
                        _LOGGER,
                        "TIP connected pid=%d process=%s kind=%s handle=%d connection=%d clients=%d",
                        client.process_id,
                        client.process_name or "unknown",
                        client.client_kind,
                        client.handle,
                        client.connection_id,
                        self.client_count,
                    )
                elif frame.is_ack:
                    self._resolve_ack(client.connection_id, frame)
                else:
                    if frame.operation == int(Operation.EDIT_SESSION_WATCHDOG):
                        _LOGGER.warning(
                            "TIP 编辑会话已由看门狗恢复 pid=%d process=%s "
                            "session=%s revision=%d",
                            client.process_id,
                            client.process_name or "unknown",
                            frame.session_id.hex[:8],
                            frame.revision,
                        )
                    self._dispatch_event(frame)
        except Exception:
            _LOGGER.exception(
                "TIP 客户端服务失败 pid=%d process=%s handle=%d",
                client.process_id,
                client.process_name or "unknown",
                client.handle,
            )
        finally:
            self._remove_client(client.connection_id)
            self._kernel32.CancelIoEx(client.handle, None)
            self._kernel32.CloseHandle(read_event)
            self._kernel32.CloseHandle(write_event)
            self._kernel32.CloseHandle(client.handle)
            self._kernel32.CloseHandle(client.outgoing_event)
            self._kernel32.CloseHandle(client.stop_event)

    def _notify_lifecycle_exit(self, error: BaseException | None) -> None:
        if self._lifecycle_notified.is_set():
            return
        self._lifecycle_notified.set()
        self._lifecycle_error = error
        loop = self._loop
        future = self._lifecycle_future
        if loop is None or future is None:
            return
        try:
            loop.call_soon_threadsafe(self._complete_lifecycle_future, future)
        except RuntimeError:
            return

    @staticmethod
    def _complete_lifecycle_future(future: asyncio.Future[None]) -> None:
        if not future.done():
            future.set_result(None)

    def _resolve_ack(self, client_handle: int, frame: Frame) -> None:
        key = (frame.session_id, frame.revision, frame.acknowledged_operation)
        with self._clients_lock:
            client = self._clients.get(client_handle)
            reply = BrokerReply(
                frame,
                process_id=client.process_id if client is not None else 0,
                process_name=client.process_name if client is not None else None,
                client_handle=client_handle,
                client_kind=client.client_kind if client is not None else "tsf",
            )
        with self._pending_lock:
            requests = list(self._pending.get(key, ()))
            completions: list[
                tuple[asyncio.Future[BrokerReply | None], BrokerReply | None]
            ] = []
            for request in requests:
                if client_handle not in request.client_handles:
                    continue
                if frame.status == int(Status.APPLIED):
                    request.client_handles.clear()
                    completions.append((request.future, reply))
                    continue
                request.client_handles.discard(client_handle)
                # A background TIP's harmless refusal cannot erase evidence
                # that the foreground TIP is still recovering a composition.
                if (
                    request.last_negative_ack is None
                    or frame.status not in SAFE_CONTEXT_REJECTIONS
                    or request.last_negative_ack.frame.status in SAFE_CONTEXT_REJECTIONS
                ):
                    request.last_negative_ack = reply
                if not request.client_handles:
                    completions.append(
                        (
                            request.future,
                            None
                            if request.unconfirmed_disconnect
                            else request.last_negative_ack,
                        )
                    )
        if not completions or self._loop is None:
            return
        for future, result in completions:
            self._loop.call_soon_threadsafe(self._set_future_result, future, result)

    def _dispatch_event(self, frame: Frame) -> None:
        if self._loop is not None and self._event_handler is not None:
            self._loop.call_soon_threadsafe(self._event_handler, frame)

    @staticmethod
    def _set_future_result(
        future: asyncio.Future[BrokerReply | None], reply: BrokerReply | None
    ) -> None:
        if not future.done():
            future.set_result(reply)

    @staticmethod
    def _safe_process_name(process_id: int) -> str | None:
        if not process_id:
            return None
        try:
            import psutil

            name = psutil.Process(process_id).name()
        except Exception:
            return None
        return name.strip() or None

    def _remove_pending(
        self,
        key: tuple[uuid.UUID, int, int],
        request: _PendingRequest,
    ) -> None:
        with self._pending_lock:
            requests = self._pending.get(key)
            if not requests:
                return
            if request in requests:
                requests.remove(request)
            if not requests:
                self._pending.pop(key, None)

    def _fail_pending(self, error: Exception) -> None:
        with self._pending_lock:
            futures = [
                request.future for group in self._pending.values() for request in group
            ]
            self._pending.clear()
        if self._loop is None:
            return
        for future in futures:
            self._loop.call_soon_threadsafe(self._set_future_exception, future, error)

    @staticmethod
    def _set_future_exception(
        future: asyncio.Future[BrokerReply | None], error: Exception
    ) -> None:
        if not future.done():
            future.set_exception(error)

    def _remove_client(self, handle: int) -> None:
        with self._clients_lock:
            client = self._clients.pop(handle, None)
            if client is None:
                client = self._handshaking.pop(handle, None)
            # The service thread must pass this lock before closing either
            # event. Never signal a handle after unregistering its owner.
            if client is not None:
                client.closing.set()
                if client.stop_event:
                    self._kernel32.SetEvent(client.stop_event)
        if client is not None:
            self._notify_client_change()
            trace(
                _LOGGER,
                "TIP disconnected pid=%d handle=%d connection=%d",
                client.process_id,
                client.handle,
                client.connection_id,
            )
            self._resolve_disconnect(handle)

    def _notify_client_change(self) -> None:
        if self._loop is not None and self._client_event is not None:
            self._loop.call_soon_threadsafe(self._update_client_event)

    def _update_client_event(self) -> None:
        if self._client_event is None:
            return
        if self.client_count:
            self._client_event.set()
        else:
            self._client_event.clear()

    def _resolve_disconnect(self, handle: int) -> None:
        with self._pending_lock:
            completions: list[asyncio.Future[BrokerReply | None]] = []
            for requests in self._pending.values():
                for request in requests:
                    if handle not in request.client_handles:
                        continue
                    request.unconfirmed_disconnect = True
                    request.client_handles.discard(handle)
                    if not request.client_handles:
                        completions.append(request.future)
        if self._loop is None:
            return
        for future in completions:
            self._loop.call_soon_threadsafe(self._set_future_result, future, None)

    def _read_exact_event(
        self,
        client: _PipeClient,
        size: int,
        read_event: int,
        write_event: int,
        deadline: float | None = None,
    ) -> bytes | None:
        result = bytearray()
        while len(result) < size:
            if client.closing.is_set() or not _remaining_ms(deadline):
                return None
            chunk_size = size - len(result)
            buf = ctypes.create_string_buffer(chunk_size)
            read = wintypes.DWORD()
            self._kernel32.ResetEvent(read_event)
            overlapped = OVERLAPPED()
            overlapped.hEvent = read_event
            completed = bool(
                self._kernel32.ReadFile(
                    client.handle,
                    buf,
                    chunk_size,
                    ctypes.byref(read),
                    ctypes.byref(overlapped),
                )
            )
            if not completed:
                if ctypes.get_last_error() != ERROR_IO_PENDING:
                    return None
                waits = (wintypes.HANDLE * 3)(
                    read_event, client.outgoing_event, client.stop_event
                )
                while True:
                    wait_result = self._kernel32.WaitForMultipleObjects(
                        3, waits, False, _remaining_ms(deadline)
                    )
                    if wait_result == WAIT_OBJECT_0:
                        if not self._kernel32.GetOverlappedResult(
                            client.handle,
                            ctypes.byref(overlapped),
                            ctypes.byref(read),
                            False,
                        ):
                            return None
                        break
                    if wait_result == WAIT_OBJECT_0 + 1:
                        if not self._flush_outgoing(client, write_event):
                            self._kernel32.CancelIoEx(
                                client.handle, ctypes.byref(overlapped)
                            )
                            self._kernel32.WaitForSingleObject(read_event, INFINITE)
                            return None
                        continue
                    if wait_result == WAIT_OBJECT_0 + 2:
                        self._kernel32.CancelIoEx(
                            client.handle, ctypes.byref(overlapped)
                        )
                        self._kernel32.WaitForSingleObject(read_event, INFINITE)
                        return None
                    if wait_result == WAIT_FAILED:
                        self._kernel32.CancelIoEx(
                            client.handle, ctypes.byref(overlapped)
                        )
                        self._kernel32.WaitForSingleObject(read_event, INFINITE)
                        return None
                    self._kernel32.CancelIoEx(client.handle, ctypes.byref(overlapped))
                    self._kernel32.WaitForSingleObject(read_event, INFINITE)
                    return None
            if read.value == 0:
                return None
            result.extend(buf.raw[: read.value])
        return bytes(result)

    def _flush_outgoing(self, client: _PipeClient, write_event: int) -> bool:
        while not self._stop.is_set() and not client.closing.is_set():
            with client.queue_lock:
                try:
                    _, data, deadline = client.outgoing.get_nowait()
                except queue.Empty:
                    return True
                client.queued_bytes -= len(data)
            # Never send an expired mutation or skip past it. Tear down this
            # generation so that the peer rolls back any partial composition.
            if not _remaining_ms(deadline) or not self._write_all_event(
                client, data, write_event, deadline
            ):
                return False
        return False

    def _write_all_event(
        self, client: _PipeClient, data: bytes, write_event: int, deadline: float
    ) -> bool:
        buffer = ctypes.create_string_buffer(data)
        offset = 0
        while offset < len(data):
            if client.closing.is_set() or not _remaining_ms(deadline):
                return False
            written = wintypes.DWORD()
            self._kernel32.ResetEvent(write_event)
            overlapped = OVERLAPPED()
            overlapped.hEvent = write_event
            if not self._kernel32.WriteFile(
                client.handle,
                ctypes.byref(buffer, offset),
                len(data) - offset,
                ctypes.byref(written),
                ctypes.byref(overlapped),
            ):
                if ctypes.get_last_error() != ERROR_IO_PENDING:
                    return False
                waits = (wintypes.HANDLE * 2)(write_event, client.stop_event)
                wait_result = self._kernel32.WaitForMultipleObjects(
                    2, waits, False, _remaining_ms(deadline)
                )
                if wait_result != WAIT_OBJECT_0:
                    self._kernel32.CancelIoEx(client.handle, ctypes.byref(overlapped))
                    self._kernel32.WaitForSingleObject(write_event, INFINITE)
                    return False
                if not self._kernel32.GetOverlappedResult(
                    client.handle,
                    ctypes.byref(overlapped),
                    ctypes.byref(written),
                    False,
                ):
                    return False
            if written.value == 0:
                return False
            offset += written.value
        return True

    def _read_exact(self, handle: int, size: int) -> bytes | None:
        result = bytearray()
        while len(result) < size:
            chunk_size = size - len(result)
            buf = ctypes.create_string_buffer(chunk_size)
            read = wintypes.DWORD()
            if not self._kernel32.ReadFile(
                handle, buf, chunk_size, ctypes.byref(read), None
            ):
                return None
            if read.value == 0:
                return None
            result.extend(buf.raw[: read.value])
        return bytes(result)

    def _write_all(self, handle: int, data: bytes) -> bool:
        buffer = ctypes.create_string_buffer(data)
        offset = 0
        while offset < len(data):
            written = wintypes.DWORD()
            if not self._kernel32.WriteFile(
                handle,
                ctypes.byref(buffer, offset),
                len(data) - offset,
                ctypes.byref(written),
                None,
            ):
                return False
            if written.value == 0:
                return False
            offset += written.value
        return True
