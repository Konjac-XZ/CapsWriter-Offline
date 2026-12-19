"""Own one blocking SDK session without consuming the asyncio executor."""

import asyncio
import contextvars
import threading
from collections import deque
from concurrent.futures import Future
from queue import Queue
from typing import Any

# Allow a new recording while a previous SDK stop is returning. Never grow
# an unbounded pool if the upstream SDK hangs in its internal thread.join().
_SLOTS = threading.BoundedSemaphore(2)


def check_audio_backlog(sdk: Any, frame_bytes: int, sample_rate: int) -> None:
    """DashScope currently accepts frames into an unbounded queue before I/O.

    Observe only the known stdlib Queue, never mutate SDK state. Other versions
    and custom recognizers retain the outer sender's normal flow control.
    """
    try:
        queue = vars(sdk).get("_stream_data")
        if type(queue) is not Queue:
            return
        pending = queue.qsize()
        full = 0 < queue.maxsize <= pending
    except Exception:
        return
    if full:
        raise BufferError("Qwen SDK audio queue is full")
    if pending * frame_bytes >= 4 * sample_rate * 2:
        raise BufferError("Qwen SDK audio queue exceeded four seconds")


class CallbackInbox:
    """Bound both callbacks and thread-safe wakeups *before* entering asyncio."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._items: deque[tuple[str, Any]] = deque()
        self._ready = asyncio.Event()
        self._wake_pending = False
        self._closed = False
        self.overflowed = False

    @staticmethod
    def _partial_id(kind: str, payload: Any) -> object:
        if (
            kind == "sentence"
            and payload.get("end_time") is None
            and not payload.get("sentence_end")
        ):
            return payload.get("sentence_id")
        return None

    def post(self, kind: str, payload: Any) -> None:
        if kind in ("open", "close") or (
            kind == "sentence" and payload.get("heartbeat")
        ):
            return
        partial = self._partial_id(kind, payload)
        with self._lock:
            if self._closed:
                return
            if (
                partial is not None
                and self._items
                and self._partial_id(*self._items[-1]) == partial
            ):
                self._items[-1] = (kind, payload)
                return
            if len(self._items) >= 128:
                # Never return a successful transcript missing a final sentence.
                self.overflowed = self._closed = True
                self._items.clear()
            else:
                self._items.append((kind, payload))
            if self._wake_pending:
                return
            self._wake_pending = True
        try:
            self._loop.call_soon_threadsafe(self._ready.set)
        except RuntimeError:
            pass  # The owning event loop has already exited.

    def close(self, *, discard: bool) -> None:
        with self._lock:
            self._closed = True
            if discard:
                self._items.clear()
        self._ready.set()

    async def get(self) -> tuple[str, Any] | None:
        while True:
            with self._lock:
                if self._items:
                    return self._items.popleft()
                if self._closed:
                    return None
                self._wake_pending = False
                self._ready.clear()
            await self._ready.wait()


class RecognitionWorker:
    def __init__(self) -> None:
        self._started: Future[None] = Future()
        self._finished: Future[None] = Future()
        self._stop = threading.Event()

    async def start(self, sdk: Any, timeout: float, **kwargs: Any) -> None:
        if not _SLOTS.acquire(blocking=False):
            raise RuntimeError("Qwen realtime workers still draining")
        context = contextvars.copy_context()
        try:
            threading.Thread(
                target=context.run,
                args=(self._run, sdk, kwargs),
                name="qwen-recognition",
                daemon=True,
            ).start()
        except BaseException:
            _SLOTS.release()
            raise
        try:
            await asyncio.wait_for(asyncio.wrap_future(self._started), timeout)
        except BaseException:
            # stop() cannot safely race start(). The worker issues it as soon
            # as the SDK has actually accepted the session, even after loop exit.
            self._stop.set()
            raise

    def _run(self, sdk: Any, kwargs: dict[str, Any]) -> None:
        try:
            if not self._started.set_running_or_notify_cancel():
                return
            self._finished.set_running_or_notify_cancel()
            try:
                sdk.start(**kwargs)
            except BaseException as exc:
                self._started.set_exception(exc)
                return
            self._started.set_result(None)
            self._stop.wait()
            try:
                sdk.stop()
            except BaseException as exc:
                self._finished.set_exception(exc)
            else:
                self._finished.set_result(None)
        finally:
            _SLOTS.release()

    async def stop(self) -> None:
        self._stop.set()
        await asyncio.wrap_future(self._finished)
