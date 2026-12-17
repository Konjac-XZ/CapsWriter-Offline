from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import logging
import platform
import time
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Protocol

from src.infra.config import config as Config
from src.infra.cosmic import Cosmic
from src.infra.runtime_logging import TRACE_LEVEL, log_event, trace
from src.polish.textbox_context import GUITHREADINFO, _get_window_process_id

from .host_processor import (
    DEFAULT_HOST_PROCESSOR_REGISTRY,
    HostApplication,
    HostProcessor,
    HostProcessorRegistry,
    RevisionDecision,
)
from .context_snapshot import TsfContextSnapshot, decode_context_snapshot
from .protocol import (
    SAFE_CONTEXT_REJECTIONS,
    CompositionStyle,
    Frame,
    Operation,
    Status,
    TrackingSnapshotKind,
)
from .text_reconciler import (
    IncrementalTextTracker,
    ReconciledText,
    TrackingProposal,
    has_meaningful_tracking_anchor,
    is_plausible_tracking_edit,
    reconcile_tracked_text,
)
from .windows_pipe import BrokerReply, WindowsNamedPipeBroker

if TYPE_CHECKING:
    from src.polish.workspace_symbols import WorkspaceSymbolContext


_LOGGER = logging.getLogger("capswriter.tsf.bridge")
TRACKING_MAX_LIFETIME_SECONDS = 120.0
TRACKING_REBASE_MAXIMUM_UTF16_UNITS = 16
TRACKING_MAXIMUM_CONSECUTIVE_REJECTIONS = 2
TRACKING_ANCHOR_THRESHOLD = 0.85
TRACKING_SINGLE_ANCHOR_THRESHOLD = 0.95
TRACKING_INTERVAL_AGREEMENT_CHARACTERS = 2


class SpeechTipBroker(Protocol):
    @property
    def startup_error(self) -> Exception | None: ...

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> bool: ...

    def stop(self) -> None: ...

    async def wait_for_lifecycle(self) -> None: ...

    async def request(
        self,
        frame: Frame,
        timeout: float,
        *,
        client_handle: int | None = None,
        client_kind: str | None = None,
    ) -> BrokerReply | None: ...

    def broadcast(self, frame: Frame) -> int: ...

    def set_event_handler(self, handler: Callable[[Frame], None] | None) -> None: ...


@dataclass(frozen=True, slots=True)
class _InputTarget:
    process_id: int
    window: int
    focus: int


def _foreground_target() -> _InputTarget | None:
    """Read the active window and native keyboard focus in a single snapshot."""
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(info)
    try:
        if not ctypes.windll.user32.GetGUIThreadInfo(0, ctypes.byref(info)):
            return None
    except (AttributeError, OSError):
        return None
    if not info.hwndActive or not info.hwndFocus:
        return None
    pid = _get_window_process_id(info.hwndFocus)
    return _InputTarget(pid, info.hwndActive, info.hwndFocus) if pid else None


@dataclass(slots=True)
class _CompositionState:
    task_id: str
    session_id: uuid.UUID
    revision: int
    captured: bool
    style: CompositionStyle
    host: HostApplication
    processor: HostProcessor
    text: str
    client_handle: int = 0
    defer_final: bool = False


@dataclass(frozen=True, slots=True)
class _TrackingRebaseRequest:
    session_id: str
    revision: int
    physical_text: str


class TsfSpeechTipBridge:
    def __init__(
        self,
        broker: Any | None = None,
        processor_registry: HostProcessorRegistry | None = None,
    ) -> None:
        self._broker = broker or WindowsNamedPipeBroker()
        self._processor_registry = processor_registry or DEFAULT_HOST_PROCESSOR_REGISTRY
        self._state: _CompositionState | None = None
        # An applied BEGIN binds its task even after a successful CANCEL.
        # A missing entry is unbound; None is bound but unverifiable.
        self._input_targets: dict[str, _InputTarget | None] = {}
        self._lifecycle_epoch = 0
        self._acquisition_uncertain = False
        self._lock = asyncio.Lock()
        self._rollback_confirmed_tasks: set[str] = set()
        self._rollback_failed_tasks: set[str] = set()
        self._committed_sessions: dict[str, str] = {}
        self._tracked_text: dict[str, str] = {}
        self._tracking_committed_text: dict[str, str] = {}
        self._tracking_tail_replacement_open: set[str] = set()
        self._tracking_processors: dict[str, HostProcessor] = {}
        self._active_tracked_session_id: str | None = None
        self._active_tracked_client_handle = 0
        self._tracking_started_at = 0.0
        self._tracking_baselines: dict[str, TsfContextSnapshot] = {}
        self._tracking_incremental: dict[str, IncrementalTextTracker] = {}
        self._tracking_current: dict[str, TsfContextSnapshot] = {}
        self._tracking_snapshot_revisions: dict[str, int] = {}
        self._tracking_rejections: dict[str, int] = {}
        self._tracking_flush_handle: asyncio.TimerHandle | None = None
        self._tracking_rebase_pending: dict[str, _TrackingRebaseRequest] = {}
        self._tracking_rebase_tasks: dict[str, asyncio.Task[None]] = {}
        set_event_handler = getattr(self._broker, "set_event_handler", None)
        if set_event_handler is not None:
            set_event_handler(self._handle_event)

    def _handle_event(self, frame: Frame) -> None:
        if frame.operation in {
            int(Operation.WORKSPACE_SYMBOL_BATCH),
            int(Operation.WORKSPACE_SYMBOL_COMMIT),
        }:
            from src.polish.workspace_symbols import WORKSPACE_SYMBOL_CACHE

            if frame.operation == int(Operation.WORKSPACE_SYMBOL_BATCH):
                WORKSPACE_SYMBOL_CACHE.ingest_batch(
                    frame.session_id,
                    frame.revision,
                    frame.text,
                )
            else:
                WORKSPACE_SYMBOL_CACHE.commit(frame.session_id, frame.text)
            return
        if frame.operation == int(Operation.NATIVE_DIAGNOSTIC):
            try:
                payload = json.loads(frame.text)
                if not isinstance(payload, dict):
                    raise ValueError("native diagnostic payload must be an object")
                fields = payload.get("fields")
                event_name = str(payload.get("event", "tsf.native_diagnostic"))
                message = str(payload.get("message", "原生 TSF 输入法诊断事件"))
                if event_name == "tsf.pipe.connected":
                    message = "原生 TSF 输入法已连接到后端"
                log_event(
                    _LOGGER,
                    str(payload.get("level", "DEBUG")),
                    event_name,
                    message,
                    native_run_id=payload.get("run_id"),
                    native_event_id=payload.get("event_id"),
                    native_fields=fields if isinstance(fields, dict) else {},
                    host_session_id=str(frame.session_id),
                )
            except Exception as exc:
                log_event(
                    _LOGGER,
                    "WARNING",
                    "tsf.native_diagnostic_invalid",
                    "收到无效的原生 TSF 诊断帧",
                    error_type=type(exc).__name__,
                    payload_chars=len(frame.text),
                )
            return
        if frame.operation == int(Operation.TRACKING_DIAGNOSTIC):
            trace(
                _LOGGER,
                "TSF tracking diagnostic session=%s revision=%d status=%s detail=%s",
                frame.session_id.hex[:8],
                frame.revision,
                self._status_name(frame.status),
                frame.text or "-",
            )
            return
        if frame.operation == int(Operation.TRACKING_SNAPSHOT):
            self._handle_tracking_snapshot(frame)
            return
        if frame.operation == int(Operation.TRACKED_TEXT_CHANGED):
            session_id = str(frame.session_id)
            trace(
                _LOGGER,
                "TSF live-range observation session=%s revision=%d chars=%d "
                "text_hash=%s active=%s text=%r",
                frame.session_id.hex[:8],
                frame.revision,
                len(frame.text),
                hashlib.sha256(frame.text.encode("utf-8")).hexdigest()[:8],
                session_id == self._active_tracked_session_id,
                frame.text,
            )
            return
        if frame.operation != int(Operation.COMPOSITION_TERMINATED):
            return
        state = self._state
        if state is None or state.session_id != frame.session_id:
            return
        state.captured = False
        rollback_trusted = (
            frame.status == int(Status.APPLIED)
            and state.processor.trust_external_termination_rollback
        )
        if rollback_trusted:
            self._rollback_confirmed_tasks.add(state.task_id)
            self._rollback_failed_tasks.discard(state.task_id)
        else:
            self._rollback_failed_tasks.add(state.task_id)
            self._rollback_confirmed_tasks.discard(state.task_id)
        _LOGGER.warning(
            "TSF 输入会话已终止 session=%s revision=%d rollback=%s "
            "trusted=%s host=%s processor=%s",
            frame.session_id.hex[:8],
            frame.revision,
            self._status_name(frame.status),
            rollback_trusted,
            state.host.process_name or "unknown",
            state.processor.name,
        )

    def _handle_tracking_snapshot(self, frame: Frame) -> None:
        session_id = str(frame.session_id)
        try:
            snapshot = decode_context_snapshot(frame.text)
            kind = TrackingSnapshotKind(frame.status)
        except (ValueError, UnicodeError):
            _LOGGER.exception(
                "TSF 跟踪快照被拒绝 session=%s revision=%d",
                frame.session_id.hex[:8],
                frame.revision,
            )
            return
        trace(
            _LOGGER,
            "TSF tracking snapshot session=%s revision=%d kind=%s "
            "target_start=%d target_end=%d text=%r",
            frame.session_id.hex[:8],
            frame.revision,
            kind.name.lower(),
            snapshot.selection_start,
            snapshot.selection_end,
            snapshot.text,
        )
        if kind is TrackingSnapshotKind.BASELINE:
            if session_id != self._active_tracked_session_id:
                _LOGGER.warning(
                    "已忽略非活动会话的 TSF 跟踪基线 session=%s active_session=%s",
                    frame.session_id.hex[:8],
                    (
                        self._active_tracked_session_id[:8]
                        if self._active_tracked_session_id
                        else "-"
                    ),
                )
                return
            self._tracking_baselines.clear()
            self._tracking_baselines[session_id] = snapshot
            self._tracking_incremental.clear()
            self._tracking_incremental[session_id] = IncrementalTextTracker(snapshot)
            self._tracking_snapshot_revisions[session_id] = frame.revision
            self._tracking_rejections[session_id] = 0
            return
        if session_id != self._active_tracked_session_id:
            _LOGGER.warning(
                "已忽略非活动会话的 TSF 跟踪快照 session=%s active_session=%s",
                frame.session_id.hex[:8],
                (
                    self._active_tracked_session_id[:8]
                    if self._active_tracked_session_id
                    else "-"
                ),
            )
            return
        if (
            self._tracking_started_at > 0
            and time.monotonic() - self._tracking_started_at
            >= TRACKING_MAX_LIFETIME_SECONDS
        ):
            self._stop_tracking(session_id, reason="lifetime_expired")
            return
        target_text = snapshot.text[snapshot.selection_start : snapshot.selection_end]
        if not target_text.strip():
            self._stop_tracking(session_id, reason="range_empty")
            return
        self._tracking_current[session_id] = snapshot
        self._tracking_snapshot_revisions[session_id] = frame.revision
        if self._tracking_flush_handle is not None:
            self._tracking_flush_handle.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._tracking_flush_handle = loop.call_later(
            0.35, self._flush_tracking_snapshot, session_id
        )

    def _flush_tracking_snapshot(self, session_id: str) -> None:
        self._tracking_flush_handle = None
        if session_id != self._active_tracked_session_id:
            return
        baseline = self._tracking_baselines.get(session_id)
        current = self._tracking_current.get(session_id)
        if baseline is None or current is None:
            return
        tracker = self._tracking_incremental.get(session_id)
        proposal = None
        mode = "incremental" if tracker is not None else "baseline_recovery"
        if tracker is not None:
            proposal = tracker.propose(current)
        else:
            result = reconcile_tracked_text(baseline, current)
            if result is not None:
                tracker = IncrementalTextTracker(baseline)
                self._tracking_incremental[session_id] = tracker
                proposal = TrackingProposal(
                    result=result,
                    next_snapshot=TsfContextSnapshot(
                        text=current.text,
                        caret_offset=result.end,
                        selection_start=result.start,
                        selection_end=result.end,
                        process_id=current.process_id,
                        process_name=current.process_name,
                    ),
                )
        if proposal is None or tracker is None:
            previous = self._tracked_text.get(session_id)
            target_text = current.text[current.selection_start : current.selection_end]
            if (
                previous is not None
                and not has_meaningful_tracking_anchor(baseline)
                and not is_plausible_tracking_edit(previous, target_text)
            ):
                log_event(
                    _LOGGER,
                    "DEBUG",
                    "tsf.tracking_candidate_rejected",
                    "TSF tracking candidate was rejected before reconciliation",
                    session_id=session_id[:8],
                    reason="content_discontinuity",
                    source="unresolved",
                    previous_chars=len(previous),
                    candidate_chars=len(target_text),
                    consecutive_rejections=self._tracking_rejections.get(session_id, 0),
                )
                self._stop_tracking(session_id, reason="content_discontinuity")
                return
            self._record_tracking_rejection(
                session_id,
                reason="reconciliation_rejected",
            )
            return
        result = proposal.result
        previous = self._tracked_text.get(session_id)
        processor = self._tracking_processors.get(session_id)
        opens_tail_replacement = (
            processor is not None
            and previous is not None
            and processor.opens_tail_replacement(previous, result.text)
        )
        if (
            opens_tail_replacement
            and session_id not in self._tracking_tail_replacement_open
        ):
            self._tracking_tail_replacement_open.add(session_id)
            trace(
                _LOGGER,
                "TSF tracking tail replacement opened session=%s",
                session_id[:8],
            )
        normalization = (
            processor.normalize_tracked_text(
                previous,
                result.text,
                committed_text=self._tracking_committed_text.get(session_id),
                preceding_text=current.text[: result.start],
                following_text=current.text[result.end :],
                tail_replacement_open=(
                    session_id in self._tracking_tail_replacement_open
                ),
            )
            if processor is not None and previous is not None
            else None
        )
        normalized_text = (
            normalization.text if normalization is not None else result.text
        )
        if normalized_text != result.text:
            trace(
                _LOGGER,
                "TSF tracking host normalization session=%s processor=%s "
                "observed_chars=%d normalized_chars=%d",
                session_id[:8],
                processor.name if processor is not None else "default",
                len(result.text),
                len(normalized_text),
            )
        representation_only = previous is not None and normalized_text == previous
        if representation_only:
            tracker.accept(proposal)
            self._tracking_rejections[session_id] = 0
            trace(
                _LOGGER,
                "TSF tracking reconciliation session=%s mode=%s "
                "alignment_score=%.3f history_matched=False "
                "representation_normalized=True",
                session_id[:8],
                mode,
                result.alignment_score,
            )
            return
        if previous is None:
            self._log_tracking_candidate_rejected(
                session_id,
                result,
                reason="history_unmatched",
                previous="",
                candidate=normalized_text,
            )
            self._stop_tracking(session_id, reason="history_unmatched")
            return
        if not (
            is_plausible_tracking_edit(previous, normalized_text)
            or self._has_strong_tracking_position_evidence(result)
        ):
            self._log_tracking_candidate_rejected(
                session_id,
                result,
                reason="content_discontinuity",
                previous=previous,
                candidate=normalized_text,
            )
            self._stop_tracking(session_id, reason="content_discontinuity")
            return
        try:
            from src.polish.llm_polish import update_finalized_text

            matched = update_finalized_text(session_id, normalized_text)
        except Exception:  # noqa: BLE001 - edit feedback is best-effort
            _LOGGER.exception(
                "更新已协调的 TSF 历史记录失败 session=%s", session_id[:8]
            )
            self._stop_tracking(session_id, reason="history_update_failed")
            return
        if not matched:
            self._log_tracking_candidate_rejected(
                session_id,
                result,
                reason="history_unmatched",
                previous=previous,
                candidate=normalized_text,
            )
            self._stop_tracking(session_id, reason="history_unmatched")
            return
        tracker.accept(proposal)
        self._tracking_rejections[session_id] = 0
        self._tracked_text[session_id] = normalized_text
        if normalization is not None:
            self._schedule_tracking_rebase(
                session_id,
                revision=self._tracking_snapshot_revisions.get(session_id, 0),
                current=current,
                result=result,
                extension_characters=normalization.tail_extension_characters,
            )
        trace(
            _LOGGER,
            "TSF tracking reconciliation session=%s mode=%s alignment_score=%.3f "
            "history_matched=%s text=%r",
            session_id[:8],
            mode,
            result.alignment_score,
            matched,
            normalized_text,
        )

    @staticmethod
    def _has_strong_tracking_position_evidence(result: ReconciledText) -> bool:
        start_delta = abs(result.mapped_interval[0] - result.native_interval[0])
        end_delta = abs(result.mapped_interval[1] - result.native_interval[1])
        if (
            start_delta > TRACKING_INTERVAL_AGREEMENT_CHARACTERS
            or end_delta > TRACKING_INTERVAL_AGREEMENT_CHARACTERS
        ):
            return False
        anchors = [
            score
            for score in (result.left_anchor_score, result.right_anchor_score)
            if score is not None
        ]
        if len(anchors) == 2:
            return min(anchors) >= TRACKING_ANCHOR_THRESHOLD
        if len(anchors) == 1:
            return anchors[0] >= TRACKING_SINGLE_ANCHOR_THRESHOLD
        return False

    def _record_tracking_rejection(self, session_id: str, *, reason: str) -> None:
        consecutive = self._tracking_rejections.get(session_id, 0) + 1
        self._tracking_rejections[session_id] = consecutive
        log_event(
            _LOGGER,
            "DEBUG",
            "tsf.tracking_reconciliation_rejected",
            "TSF tracking reconciliation candidate was rejected",
            session_id=session_id[:8],
            reason=reason,
            consecutive_rejections=consecutive,
        )
        if consecutive >= TRACKING_MAXIMUM_CONSECUTIVE_REJECTIONS:
            self._stop_tracking(
                session_id,
                reason="repeated_reconciliation_rejection",
            )

    def _log_tracking_candidate_rejected(
        self,
        session_id: str,
        result: ReconciledText,
        *,
        reason: str,
        previous: str,
        candidate: str,
    ) -> None:
        log_event(
            _LOGGER,
            "DEBUG",
            "tsf.tracking_candidate_rejected",
            "TSF tracking candidate was rejected before history update",
            session_id=session_id[:8],
            reason=reason,
            source=result.source,
            previous_chars=len(previous),
            candidate_chars=len(candidate),
            alignment_score=round(result.alignment_score, 4),
            text_score=round(result.text_score, 4),
            left_anchor_score=(
                round(result.left_anchor_score, 4)
                if result.left_anchor_score is not None
                else None
            ),
            right_anchor_score=(
                round(result.right_anchor_score, 4)
                if result.right_anchor_score is not None
                else None
            ),
            mapped_native_start_delta=abs(
                result.mapped_interval[0] - result.native_interval[0]
            ),
            mapped_native_end_delta=abs(
                result.mapped_interval[1] - result.native_interval[1]
            ),
            consecutive_rejections=self._tracking_rejections.get(session_id, 0),
        )

    def _schedule_tracking_rebase(
        self,
        session_id: str,
        *,
        revision: int,
        current: TsfContextSnapshot,
        result: ReconciledText,
        extension_characters: int,
    ) -> None:
        if (
            session_id != self._active_tracked_session_id
            or session_id not in self._tracking_tail_replacement_open
            or extension_characters <= 0
            or revision <= 0
        ):
            return
        following = current.text[result.end :]
        extension = following[:extension_characters]
        if (
            len(extension) != extension_characters
            or "\r" in extension
            or "\n" in extension
        ):
            return
        extension_units = len(extension.encode("utf-16-le")) // 2
        if not 1 <= extension_units <= TRACKING_REBASE_MAXIMUM_UTF16_UNITS:
            return
        physical_text = current.text[result.start : result.end] + extension
        if (
            physical_text
            != current.text[result.start : result.end + extension_characters]
        ):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        request = _TrackingRebaseRequest(session_id, revision, physical_text)
        pending = self._tracking_rebase_pending.get(session_id)
        if pending is not None and revision <= pending.revision:
            return
        self._tracking_rebase_pending[session_id] = request
        task = self._tracking_rebase_tasks.get(session_id)
        if task is None or task.done():
            self._tracking_rebase_tasks[session_id] = loop.create_task(
                self._run_tracking_rebase_worker(session_id)
            )

    async def _run_tracking_rebase_worker(self, session_id: str) -> None:
        try:
            while session_id == self._active_tracked_session_id:
                request = self._tracking_rebase_pending.pop(session_id, None)
                if request is None:
                    return
                trace(
                    _LOGGER,
                    "TSF tracking rebase requested session=%s revision=%d chars=%d",
                    session_id[:8],
                    request.revision,
                    len(request.physical_text),
                )
                ack = await self._request_applied(
                    Frame(
                        Operation.TRACKING_REBASE,
                        uuid.UUID(session_id),
                        request.revision,
                        request.physical_text,
                    ),
                    client_handle=self._active_tracked_client_handle,
                )
                if ack is None:
                    _LOGGER.debug(
                        "TSF tracking rebase not applied session=%s revision=%d",
                        session_id[:8],
                        request.revision,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - tracking recovery is best-effort
            _LOGGER.exception("TSF 跟踪重定位任务失败 session=%s", session_id[:8])
        finally:
            current_task = asyncio.current_task()
            if self._tracking_rebase_tasks.get(session_id) is current_task:
                self._tracking_rebase_tasks.pop(session_id, None)
            if (
                session_id == self._active_tracked_session_id
                and session_id in self._tracking_rebase_pending
            ):
                loop = asyncio.get_running_loop()
                self._tracking_rebase_tasks[session_id] = loop.create_task(
                    self._run_tracking_rebase_worker(session_id)
                )

    def _cancel_tracking_rebases(self) -> None:
        self._tracking_rebase_pending.clear()
        tasks = tuple(self._tracking_rebase_tasks.values())
        self._tracking_rebase_tasks.clear()
        for task in tasks:
            task.cancel()

    def _stop_tracking(self, session_id: str, *, reason: str) -> None:
        if session_id != self._active_tracked_session_id:
            return
        client_handle = self._active_tracked_client_handle
        revision = self._tracking_snapshot_revisions.get(session_id, 0) + 1
        if client_handle:
            try:
                asyncio.get_running_loop().create_task(
                    self._request_applied(
                        Frame(Operation.STOP_TRACKING, uuid.UUID(session_id), revision),
                        client_handle=client_handle,
                    )
                )
            except RuntimeError:
                pass
        if self._tracking_flush_handle is not None:
            self._tracking_flush_handle.cancel()
            self._tracking_flush_handle = None
        self._active_tracked_session_id = None
        self._active_tracked_client_handle = 0
        self._cancel_tracking_rebases()
        self._tracking_started_at = 0.0
        self._tracked_text.clear()
        self._tracking_committed_text.clear()
        self._tracking_tail_replacement_open.clear()
        self._tracking_processors.clear()
        self._tracking_baselines.clear()
        self._tracking_incremental.clear()
        self._tracking_current.clear()
        self._tracking_snapshot_revisions.clear()
        self._tracking_rejections.clear()
        _LOGGER.debug(
            "TSF tracking stopped session=%s reason=%s", session_id[:8], reason
        )

    def take_confirmed_termination_rollback(self, task_id: str | None) -> bool:
        """Consume proof that an externally terminated composition was erased."""
        if task_id is None or task_id not in self._rollback_confirmed_tasks:
            return False
        self._rollback_confirmed_tasks.remove(task_id)
        if self._state is not None and self._state.task_id == task_id:
            self._state = None
        return True

    def take_failed_termination_rollback(self, task_id: str | None) -> bool:
        """Consume an untrusted or failed external-termination rollback."""
        if task_id is None or task_id not in self._rollback_failed_tasks:
            return False
        self._rollback_failed_tasks.remove(task_id)
        if self._state is not None and self._state.task_id == task_id:
            self._state = None
        return True

    @property
    def enabled(self) -> bool:
        return (
            bool(getattr(Config, "tsf_speech_tip_enabled", False))
            and platform.system() == "Windows"
        )

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> bool:
        return self.enabled and self._broker.start(loop)

    def reset_route_log(self) -> None:
        reset = getattr(self._broker, "reset_vscode_route_log", None)
        if reset is not None:
            reset()

    @property
    def startup_error(self) -> Exception | None:
        return self._broker.startup_error

    def stop(self) -> None:
        self._lifecycle_epoch += 1
        if self._active_tracked_session_id is not None:
            self._stop_tracking(
                self._active_tracked_session_id, reason="bridge_stopped"
            )
        else:
            self._cancel_tracking_rebases()
        self._broker.stop()
        self._retire_disconnected_composition()

    async def wait_until_stopped(self) -> None:
        """Expose the accept-thread lifetime to the runtime supervisor."""
        wait_for_lifecycle = getattr(self._broker, "wait_for_lifecycle", None)
        if wait_for_lifecycle is None:
            raise RuntimeError("TSF broker does not expose lifecycle supervision")
        await wait_for_lifecycle()

    def get_status_snapshot(self) -> dict[str, object]:
        """Return content-free operational state for the private diagnostics GUI."""
        state = self._state
        clients = getattr(self._broker, "client_snapshots", ())
        startup_error = self.startup_error
        return {
            "enabled": self.enabled,
            "server_running": bool(getattr(self._broker, "is_running", False)),
            "client_count": int(getattr(self._broker, "client_count", 0) or 0),
            "clients": list(clients),
            "startup_error": str(startup_error) if startup_error else None,
            "composition": (
                {
                    "active": True,
                    "task_id": state.task_id,
                    "session_id": str(state.session_id),
                    "revision": state.revision,
                    "captured": state.captured,
                    "style": state.style.name.lower(),
                    "host_process_id": state.host.process_id,
                    "host_process_name": state.host.process_name or "unknown",
                    "processor": state.processor.name,
                    "defer_final": state.defer_final,
                }
                if state is not None
                else {"active": False}
            ),
        }

    def owns_task(self, task_id: str | None) -> bool:
        self._retire_disconnected_composition()
        return bool(
            task_id
            and self._state is not None
            and self._state.task_id == task_id
            and self._state.captured
        )

    def _retire_disconnected_composition(self) -> None:
        """Release a dead connection without claiming its text was rolled back.

        A missing ACK alone is not proof of disconnect. Only the broker's exact
        connection identity permits retiring ownership, so a transient timeout
        on a live composition still blocks unsafe replacement.
        """
        state = self._state
        has_client = getattr(self._broker, "has_client", None)
        if (
            state is None
            or not state.client_handle
            or has_client is None
            or has_client(state.client_handle)
        ):
            return
        if state.captured:
            self._acquisition_uncertain = True
            self._rollback_confirmed_tasks.discard(state.task_id)
            self._rollback_failed_tasks.add(state.task_id)
        self._state = None
        log_event(
            _LOGGER,
            "WARNING",
            "tsf.composition_connection_lost",
            "TSF 会话连接已失效，已解除对后续任务的占用",
            task_id=state.task_id,
            session_id=str(state.session_id),
            connection_id=state.client_handle,
            host_process_id=state.host.process_id,
            host_process_name=state.host.process_name,
            rollback_confirmed=False,
        )

    def _composition_is_current(self, state: _CompositionState) -> bool:
        self._retire_disconnected_composition()
        return self._state is state and state.captured

    def take_committed_session_id(self, task_id: str | None) -> str | None:
        if task_id is None:
            return None
        session_id = self._committed_sessions.pop(task_id, None)
        trace(
            _LOGGER,
            "TSF tracking history binding task=%s session=%s found=%s",
            task_id,
            session_id[:8] if session_id else "-",
            session_id is not None,
        )
        return session_id

    def get_tracked_text(self, session_id: str) -> str | None:
        return self._tracked_text.get(session_id)

    @staticmethod
    def _ack_timeout() -> float:
        return max(
            0.01,
            float(getattr(Config, "tsf_speech_tip_ack_timeout_ms", 150)) / 1000.0,
        )

    @staticmethod
    def _context_timeout() -> float:
        return max(
            0.01,
            float(getattr(Config, "tsf_speech_tip_context_timeout_ms", 500)) / 1000.0,
        )

    async def _request_applied(
        self,
        frame: Frame,
        *,
        timeout: float | None = None,
        client_handle: int = 0,
        client_kind: str | None = None,
        accept_rejection: bool = False,
    ) -> BrokerReply | None:
        started = time.monotonic()
        clients_before = getattr(self._broker, "client_count", None)
        try:
            request_timeout = self._ack_timeout() if timeout is None else timeout
            if client_handle:
                ack = await self._broker.request(
                    frame, request_timeout, client_handle=client_handle
                )
            elif client_kind:
                ack = await self._broker.request(
                    frame,
                    request_timeout,
                    client_kind=client_kind,
                )
            else:
                ack = await self._broker.request(frame, request_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - IPC diagnostics must not fail ASR
            self._log_request_result(
                frame,
                started,
                "transport_error",
                clients_before,
                error=type(exc).__name__,
            )
            return None
        ack_frame = ack.frame if ack is not None else None
        valid_ack = bool(
            ack_frame
            and ack_frame.is_ack
            and ack_frame.acknowledged_operation == int(frame.operation)
            and ack_frame.session_id == frame.session_id
            and ack_frame.revision == frame.revision
        )
        applied = (
            valid_ack
            and ack_frame is not None
            and ack_frame.status == int(Status.APPLIED)
        )
        if ack is None:
            has_client = getattr(self._broker, "has_client", None)
            if (
                client_handle
                and has_client is not None
                and not has_client(client_handle)
            ):
                result = "target_disconnected"
            else:
                result = (
                    "no_clients" if clients_before == 0 else "timeout_or_disconnect"
                )
        elif ack_frame is None or not ack_frame.is_ack:
            result = "invalid_response"
        else:
            result = self._status_name(ack_frame.status)
        self._log_request_result(frame, started, result, clients_before)
        return ack if applied or (accept_rejection and valid_ack) else None

    async def _acquire_applied(
        self, frame: Frame, *, timeout: float, accept_rejection: bool = False
    ) -> BrokerReply | None:
        acquire = getattr(self._broker, "acquire", None)
        if acquire is None:
            return await self._request_applied(
                frame, timeout=timeout, accept_rejection=accept_rejection
            )
        started = time.monotonic()
        clients_before = getattr(self._broker, "client_count", None)
        try:
            reply = await acquire(frame, timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - IPC diagnostics must not fail ASR
            self._log_request_result(
                frame,
                started,
                "transport_error",
                clients_before,
                error=type(exc).__name__,
            )
            return None
        reply_frame = reply.frame if reply is not None else None
        if not (
            reply_frame
            and reply_frame.is_ack
            and reply_frame.acknowledged_operation == int(frame.operation)
            and reply_frame.session_id == frame.session_id
            and reply_frame.revision == frame.revision
        ):
            return None
        self._log_request_result(
            frame, started, self._status_name(reply_frame.status), clients_before
        )
        return (
            reply
            if accept_rejection or reply_frame.status == int(Status.APPLIED)
            else None
        )

    async def query_context(self) -> TsfContextSnapshot | None:
        if not self.enabled:
            trace(_LOGGER, "TSF context query unavailable reason=bridge_disabled")
            return None

        timeout = self._context_timeout()
        started = time.monotonic()
        if getattr(self._broker, "client_count", None) == 0:
            wait_for_client = getattr(self._broker, "wait_for_client", None)
            if wait_for_client is not None:
                try:
                    if not await wait_for_client(timeout):
                        trace(
                            _LOGGER,
                            "TSF context query unavailable reason=no_tip_client "
                            "timeout_ms=%.1f",
                            timeout * 1000.0,
                        )
                        return None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - UIA can still provide context
                    trace(
                        _LOGGER,
                        "TSF context query unavailable reason=client_wait_failed "
                        "error=%s",
                        type(exc).__name__,
                    )
                    return None
        remaining = max(0.01, timeout - (time.monotonic() - started))
        async with self._lock:
            reply = await self._acquire_applied(
                Frame(Operation.QUERY_CONTEXT, uuid.uuid4(), 1),
                timeout=remaining,
            )
        if reply is None or not reply.frame.text:
            trace(
                _LOGGER,
                "TSF context query unavailable reason=%s",
                "request_failed" if reply is None else "empty_payload",
            )
            return None
        try:
            snapshot = decode_context_snapshot(
                reply.frame.text,
                process_id=reply.process_id,
                process_name=reply.process_name,
            )
            trace(
                _LOGGER,
                "TSF context decoded process=%s pid=%d chars=%d caret=%d "
                "selection_start=%d selection_end=%d text=%r",
                snapshot.process_name or "unknown",
                snapshot.process_id,
                len(snapshot.text),
                snapshot.caret_offset,
                snapshot.selection_start,
                snapshot.selection_end,
                snapshot.text,
            )
            return snapshot
        except ValueError as exc:
            _LOGGER.warning(
                "TSF 上下文响应被拒绝 process=%s pid=%d error=%s payload=%r",
                reply.process_name or "unknown",
                reply.process_id,
                type(exc).__name__,
                reply.frame.text,
            )
            return None

    async def query_workspace_symbol_contexts(
        self,
        text: str = "",
    ) -> tuple[WorkspaceSymbolContext, ...]:
        """Return every VS Code companion's small symbol-cache selector."""
        from src.polish.workspace_symbols import decode_workspace_symbol_context

        if not self.enabled:
            return ()
        timeout = (
            self._context_timeout() if text else min(self._context_timeout(), 0.15)
        )
        frame = Frame(
            Operation.QUERY_WORKSPACE_SYMBOL_CONTEXT,
            uuid.uuid4(),
            1,
            text=text,
            # Leave time for the companion to serialize and return completed results.
            status=max(1, min(400, int(timeout * 1000) - 35)) if text else 0,
        )
        request_all = getattr(self._broker, "request_all", None)
        if request_all is None:
            reply = await self._request_applied(
                frame,
                timeout=timeout,
                client_kind="vscode-companion/1",
            )
            replies = (reply,) if reply is not None else ()
        else:
            try:
                replies = await request_all(
                    frame,
                    timeout,
                    client_kind="vscode-companion/1",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - symbol context is optional
                trace(
                    _LOGGER,
                    "Workspace symbol context query failed error=%s",
                    type(exc).__name__,
                )
                return ()

        contexts: list[WorkspaceSymbolContext] = []
        for reply in replies:
            reply_frame = reply.frame
            if (
                not reply_frame.text
                or not reply_frame.is_ack
                or reply_frame.acknowledged_operation != int(frame.operation)
                or reply_frame.session_id != frame.session_id
                or reply_frame.revision != frame.revision
                or reply_frame.status != int(Status.APPLIED)
            ):
                continue
            try:
                contexts.append(
                    replace(
                        decode_workspace_symbol_context(reply_frame.text),
                        companion_handle=reply.client_handle,
                    )
                )
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                trace(
                    _LOGGER,
                    "Workspace symbol context rejected error=%s",
                    type(exc).__name__,
                )
        trace(
            _LOGGER,
            "Workspace symbol contexts collected companions=%d targeted_symbols=%d",
            len(contexts),
            sum(len(context.symbols) for context in contexts),
        )
        return tuple(contexts)

    async def query_workspace_symbol_context(self) -> WorkspaceSymbolContext | None:
        """Return one selector for compatibility with existing callers."""
        contexts = await self.query_workspace_symbol_contexts()
        return contexts[0] if contexts else None

    @staticmethod
    def _status_name(status: int) -> str:
        try:
            return Status(status).name.lower()
        except ValueError:
            return f"unknown_{status}"

    @staticmethod
    def _operation_name(operation: int) -> str:
        try:
            return Operation(operation).name.lower()
        except ValueError:
            return f"unknown_{operation}"

    def _log_request_result(
        self,
        frame: Frame,
        started: float,
        result: str,
        clients: int | None,
        *,
        error: str | None = None,
    ) -> None:
        message = (
            "TSF request op=%s session=%s revision=%d style=%d chars=%d "
            "clients=%s result=%s elapsed_ms=%.1f%s"
        )
        args = (
            self._operation_name(int(frame.operation)),
            frame.session_id.hex[:8],
            frame.revision,
            int(frame.status),
            len(frame.text),
            clients if clients is not None else "unknown",
            result,
            (time.monotonic() - started) * 1000.0,
            f" error={error}" if error else "",
        )
        if result == Status.APPLIED.name.lower():
            trace(_LOGGER, message, *args)
        elif int(frame.operation) in {
            int(Operation.STOP_TRACKING),
            int(Operation.TRACKING_REBASE),
            int(Operation.QUERY_WORKSPACE_SYMBOL_CONTEXT),
        }:
            _LOGGER.debug(message, *args)
        else:
            _LOGGER.warning(message, *args)
        if (
            frame.text
            and int(frame.operation) != int(Operation.TRACKING_REBASE)
            and _LOGGER.isEnabledFor(TRACE_LEVEL)
        ):
            trace(
                _LOGGER,
                "TSF request payload op=%s session=%s revision=%d text_hash=%s text=%r",
                self._operation_name(int(frame.operation)),
                frame.session_id.hex[:8],
                frame.revision,
                hashlib.sha256(frame.text.encode("utf-8")).hexdigest()[:8],
                frame.text,
            )

    def can_fallback_to_foreground(self, task_id: str) -> bool:
        if task_id not in self._input_targets:
            return True
        target = self._input_targets[task_id]
        return target is not None and target == _foreground_target()

    def release_input_target(self, task_id: str) -> None:
        self._input_targets.pop(task_id, None)

    async def begin_or_revise(
        self,
        task_id: str,
        text: str,
        style: CompositionStyle = CompositionStyle.TRANSCRIPTION,
    ) -> bool:
        if not self.enabled:
            return False
        async with self._lock:
            lifecycle_epoch = self._lifecycle_epoch
            self._retire_disconnected_composition()
            if task_id in self._rollback_failed_tasks and (
                self._state is None or self._state.task_id == task_id
            ):
                return False
            if self._state is not None and self._state.task_id == task_id:
                state = self._state
                if not state.captured:
                    return False
                if state.defer_final:
                    return False
                if (
                    state.processor.process_revision(text, style)
                    is RevisionDecision.DEFER_FINAL
                ):
                    return await self._defer_to_final(state)
                state.revision += 1
                applied = await self._request_applied(
                    Frame(
                        Operation.REVISE,
                        state.session_id,
                        state.revision,
                        text,
                        status=style,
                    ),
                    client_handle=state.client_handle,
                )
                if not self._composition_is_current(state):
                    return False
                if applied:
                    state.style = style
                    state.text = text
                return applied is not None

            # A deferred/terminated preview must not acquire a new foreground
            # client when another revision arrives for the same task.
            if task_id in self._input_targets:
                return False

            # Once a new speech task starts, no later edit event may revise the
            # preceding history item. This also protects against hosts whose
            # committed TSF range has forward gravity.
            if self._active_tracked_session_id is not None:
                self._stop_tracking(
                    self._active_tracked_session_id, reason="new_speech_task"
                )

            if self._state is not None and self._state.captured:
                previous = self._state
                previous.revision += 1
                cancelled = await self._request_applied(
                    Frame(
                        Operation.CANCEL,
                        previous.session_id,
                        previous.revision,
                    ),
                    client_handle=previous.client_handle,
                )
                if cancelled:
                    if self._state is previous:
                        self._state = None
                    self._rollback_failed_tasks.discard(previous.task_id)
                else:
                    self._retire_disconnected_composition()
                    if self._state is not None:
                        self._rollback_failed_tasks.add(task_id)
                        return False

            self._rollback_confirmed_tasks.discard(task_id)
            self._rollback_failed_tasks.discard(task_id)
            target = _foreground_target()
            session_id = uuid.uuid4()
            acquire = getattr(self._broker, "acquire", None)
            selected = (
                await self._acquire_applied(
                    Frame(Operation.QUERY_CONTEXT, uuid.uuid4(), 1),
                    timeout=self._context_timeout(),
                    accept_rejection=True,
                )
                if acquire is not None
                else None
            )
            if lifecycle_epoch != self._lifecycle_epoch:
                self._rollback_failed_tasks.add(task_id)
                return False
            if acquire is not None:
                if selected is None:
                    # No response while a native client exists can mean that
                    # its old composition is still behind the recovery barrier.
                    # A recent unconfirmed disconnect also keeps this uncertain
                    # during the gap before that client reconnects.
                    if (
                        self._acquisition_uncertain
                        or getattr(self._broker, "client_count", None) != 0
                    ):
                        self._rollback_failed_tasks.add(task_id)
                    return False
                if selected.frame.status != int(Status.APPLIED):
                    if selected.frame.status not in SAFE_CONTEXT_REJECTIONS:
                        self._rollback_failed_tasks.add(task_id)
                    else:
                        self._acquisition_uncertain = False
                    return False
            host = HostApplication(
                selected.process_id if selected is not None else 0,
                selected.process_name if selected is not None else None,
            )
            state = _CompositionState(
                task_id,
                session_id,
                1,
                True,
                style,
                host,
                self._processor_registry.resolve(host),
                text,
                selected.client_handle if selected is not None else 0,
                defer_final=True,
            )
            self._state = state
            reply = await self._request_applied(
                Frame(
                    Operation.BEGIN,
                    session_id,
                    state.revision,
                    text,
                    status=style,
                ),
                client_handle=state.client_handle,
                accept_rejection=True,
            )
            begin_applied = reply is not None and reply.frame.status == int(
                Status.APPLIED
            )
            if begin_applied and reply is not None:
                self._input_targets[task_id] = (
                    target
                    if target is not None
                    and target.process_id == reply.process_id
                    and target == _foreground_target()
                    else None
                )
            if not self._composition_is_current(state):
                return False
            state.defer_final = not begin_applied
            if begin_applied and reply is not None:
                self._acquisition_uncertain = False
                state.client_handle = reply.client_handle or state.client_handle
                state.host = HostApplication(reply.process_id, reply.process_name)
                state.processor = self._processor_registry.resolve(state.host)
                trace(
                    _LOGGER,
                    "TSF host selected session=%s pid=%d process=%s processor=%s",
                    state.session_id.hex[:8],
                    state.host.process_id,
                    state.host.process_name or "unknown",
                    state.processor.name,
                )
                if (
                    state.processor.process_revision(text, style)
                    is RevisionDecision.DEFER_FINAL
                ):
                    return await self._defer_to_final(state)
            if not begin_applied:
                # A foreground edit session can finish just after our timeout.
                # Queue a higher revision cancel so a late BEGIN cannot coexist
                # with the legacy keyboard/paste fallback.
                state.revision += 1
                cancelled = await self._request_applied(
                    Frame(Operation.CANCEL, state.session_id, state.revision),
                    client_handle=state.client_handle,
                )
                if cancelled:
                    self._rollback_failed_tasks.discard(task_id)
                safe_rejection = (
                    reply is not None and reply.frame.status in SAFE_CONTEXT_REJECTIONS
                )
                state.captured = not cancelled and not safe_rejection
                if not cancelled and not safe_rejection:
                    # An unacknowledged BEGIN may already have changed text.
                    # Retain uncertain ownership until verified cancellation or
                    # exact-connection retirement; never authorize a paste.
                    state.captured = True
                if self._state is not state:
                    if not cancelled and not safe_rejection:
                        self._rollback_failed_tasks.add(task_id)
                    return False
                self._retire_disconnected_composition()
                return False
            return state.captured

    async def _defer_to_final(self, state: _CompositionState) -> bool:
        state.defer_final = True
        trace(
            _LOGGER,
            "TSF host processor deferred revision session=%s process=%s "
            "processor=%s decision=%s",
            state.session_id.hex[:8],
            state.host.process_name or "unknown",
            state.processor.name,
            RevisionDecision.DEFER_FINAL.value,
        )
        state.revision += 1
        cancelled = await self._request_applied(
            Frame(Operation.CANCEL, state.session_id, state.revision),
            client_handle=state.client_handle,
        )
        if cancelled:
            self._rollback_failed_tasks.discard(state.task_id)
        if cancelled is not None and self._state is state:
            self._state = None
        return False

    async def commit(self, task_id: str, final_text: str | None = None) -> bool:
        async with self._lock:
            self._retire_disconnected_composition()
            state = self._state
            if state is None or state.task_id != task_id or not state.captured:
                return False
            if state.defer_final:
                return False
            if final_text is not None:
                if state.defer_final:
                    return False
                if (
                    state.processor.process_revision(final_text, state.style)
                    is RevisionDecision.DEFER_FINAL
                ):
                    state.defer_final = True
                    trace(
                        _LOGGER,
                        "TSF host processor deferred final commit session=%s "
                        "process=%s processor=%s decision=%s",
                        state.session_id.hex[:8],
                        state.host.process_name or "unknown",
                        state.processor.name,
                        RevisionDecision.DEFER_FINAL.value,
                    )
                    return False
                state.revision += 1
                revised = await self._request_applied(
                    Frame(
                        Operation.REVISE,
                        state.session_id,
                        state.revision,
                        final_text,
                        status=state.style,
                    ),
                    client_handle=state.client_handle,
                )
                if not revised or not self._composition_is_current(state):
                    return False
                state.text = final_text
            # Escape can arrive while the host acknowledges the final REVISE.
            # Let the caller roll back the composition instead of committing it.
            if Cosmic.is_abandoned(task_id):
                return False
            state.revision += 1
            session_id = str(state.session_id)
            self._active_tracked_session_id = session_id
            self._active_tracked_client_handle = state.client_handle
            self._tracking_started_at = time.monotonic()
            self._tracked_text.clear()
            self._tracked_text[session_id] = state.text
            self._tracking_committed_text.clear()
            self._tracking_committed_text[session_id] = state.text
            self._tracking_tail_replacement_open.clear()
            self._cancel_tracking_rebases()
            self._tracking_processors.clear()
            self._tracking_processors[session_id] = state.processor
            committed = await self._request_applied(
                Frame(Operation.COMMIT, state.session_id, state.revision),
                client_handle=state.client_handle,
            )
            if committed:
                self._committed_sessions[task_id] = session_id
                if self._state is state:
                    self._state = None
                self._rollback_failed_tasks.discard(task_id)
            else:
                self._stop_tracking(session_id, reason="commit_failed")
            return committed is not None

    async def cancel(self, task_id: str | None = None) -> bool:
        async with self._lock:
            self._retire_disconnected_composition()
            state = self._state
            if state is None or (task_id is not None and state.task_id != task_id):
                return False
            if state.captured:
                state.revision += 1
                cancelled = await self._request_applied(
                    Frame(Operation.CANCEL, state.session_id, state.revision),
                    client_handle=state.client_handle,
                )
                if cancelled and self._state is state:
                    self._state = None
                if cancelled:
                    self._rollback_failed_tasks.discard(state.task_id)
                return cancelled is not None
            self._state = None
            return False


_bridge = TsfSpeechTipBridge()


def get_tsf_speech_tip_bridge() -> TsfSpeechTipBridge:
    return _bridge
