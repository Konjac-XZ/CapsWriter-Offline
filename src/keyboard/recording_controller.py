"""Start, stop and restore recordings on the shared Core Audio worker."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path

from src.audio.send_audio import send_audio
from src.audio.stream import stream_start, stream_stop
from src.infra.async_submission import submit_coroutine_threadsafe
from src.infra.config import config as Config
from src.pipeline.channels import DictationChannels
from src.infra.gui_output import gui_event
from src.infra.my_status import Status
from src.infra.runtime_logging import log_event
from src.keyboard import play_music
from src.keyboard.hotkey_timing import SLOW_MS, debug_log, timed_step
from src.keyboard.recording_media import RecordingMedia
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode

_LOGGER = logging.getLogger("capswriter.keyboard.recording_controller")


def emit_status_overlay(
    action: str, state: str | None = None, *, feedback_id: str | None = None
) -> None:
    if not Config.show_listening_overlay:
        return
    try:
        payload = {"action": action, "emitted_at": time.time()}
        if state:
            payload["state"] = state
        if feedback_id:
            payload["feedback_id"] = feedback_id
        gui_event("status_overlay", **payload)
    except Exception:
        _LOGGER.debug("更新录音状态浮层失败", exc_info=True)


class RecordingController:
    """Serialize device and media changes. Only cancellation bypasses the worker."""

    def __init__(
        self,
        enqueue: Callable[[Callable[[], None]], Future[None]],
        *,
        channels: DictationChannels,
    ) -> None:
        self.channels = channels
        self.enqueue = enqueue
        self.status = Status("开始录音", spinner="point")
        self._feedback_lock = threading.Lock()
        self.media: RecordingMedia | None = None

    def _show_processing_if_unfinished(self, job: DictationTask) -> None:
        if (
            self.channels.dictation.current is job
            and not job.result_done
            and not job.cancelled
        ):
            emit_status_overlay("show", "transcribing")

    def _abort_start(self, job: DictationTask, *, skipped: bool = False) -> None:
        try:
            if self.channels.capture.active:
                self.cancel(job.task_id)
            elif skipped and self.channels.dictation.current is job:
                # The worker may already have shown "transcribing" on a rapid
                # finish. No sender will publish a terminal event to hide it.
                emit_status_overlay("hide")
        finally:
            self.channels.dictation.abort_start(job)

    def _submit_sender(
        self, job: DictationTask, loop: asyncio.AbstractEventLoop
    ) -> bool:
        # Cancelling a concurrent Future can win before the coroutine has a
        # first turn (including its finally), or race that turn on the loop.
        # Exactly one side takes responsibility for releasing the reservation.
        pending = True
        lock = threading.Lock()

        def take_pending() -> bool:
            nonlocal pending
            with lock:
                was_pending = pending
                pending = False
                return was_pending

        async def run() -> None:
            if not take_pending():
                return
            try:
                await send_audio(job=job, channels=self.channels)
            finally:
                # A sender failing before the stop boundary leaves the microphone
                # open. Recheck ownership on the COM worker before restoring it.
                if self.channels.capture.recording_id == job.task_id:
                    self.enqueue(lambda: self.cancel(job.task_id))

        def release_unstarted(completed: Future[None]) -> None:
            if completed.cancelled() and take_pending():
                job.request_cancel()
                self.enqueue(lambda: self._abort_start(job, skipped=True))

        submitted = None
        try:
            submitted = submit_coroutine_threadsafe(
                run(), loop, operation="shortcut.send_audio"
            )
            if submitted is None:
                return False
            submitted.add_done_callback(release_unstarted)
            return not submitted.cancelled()
        finally:
            if submitted is None:
                self._abort_start(job)

    def _begin(
        self,
        job: DictationTask,
        loop: asyncio.AbstractEventLoop,
        feedback_id: str | None,
    ) -> float:
        feedback = {"feedback_id": feedback_id} if feedback_id else {}

        def show_listening(expected_id: str, captured_at: float) -> None:
            with self._feedback_lock:
                if self.channels.capture.recording_id != expected_id or job.cancelled:
                    return
                self.status.start()
                emit_status_overlay("show", "listening", **feedback)
                log_event(
                    _LOGGER,
                    "INFO",
                    "recording.listening_started",
                    "正在聆听……",
                    forward_to_gui=True,
                    started_at=started_at,
                    input_ready_at=captured_at,
                    task_id=expected_id,
                    key_to_listening_ms=(time.monotonic() - started_tick) * 1000.0,
                    **feedback,
                )

        if Config.play_start_music:
            with timed_step("launch:play_start_music"):
                play_music.play_feedback_sound(
                    "start",
                    Config.start_music_path,
                    Config.start_music_volume,
                    **feedback,
                )
        started_at = time.time()
        started_tick = time.monotonic()
        with self._feedback_lock:
            with timed_step("launch:queue_begin"):
                self.channels.capture.begin(
                    job,
                    started_at,
                    loop=loop,
                    on_input_ready=show_listening,
                    started_tick=started_tick,
                )
            emit_status_overlay("show", "starting", **feedback)
        return started_tick

    def start(self, mode: RecordingMode, *, feedback_id: str | None = None) -> None:
        action_start = time.perf_counter()
        loop = self.channels.loop
        # Reserve before any cue or device work so immediate Esc sees this job.
        with self.channels.capture.lock:
            if self.channels.capture.active:
                return
            job = self.channels.dictation.claim(mode) if loop is not None else None
            previous = self.channels.dictation.current if job is None else None
        if previous is not None:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(self._show_processing_if_unfinished, previous)
            else:
                self._show_processing_if_unfinished(previous)
            log_event(
                _LOGGER,
                "WARNING",
                "transcription.start_deferred",
                "上一条录音仍在处理中，请稍候",
            )
        if job is None or loop is None:
            return
        try:
            started_tick = self._begin(job, loop, feedback_id)
        except Exception:
            self._abort_start(job)
            raise

        try:
            with timed_step("launch:stream_start"):
                reused = stream_start()
            debug_log(f"launch:stream_reused={str(reused).lower()}")
            log_event(
                _LOGGER,
                "DEBUG",
                "recording.stream_started" if reused else "recording.waiting_for_input",
                "录音流已启动" if reused else "等待默认输入设备就绪",
                stream_reused=reused,
                task_id=job.task_id,
                key_to_stream_started_ms=(time.monotonic() - started_tick) * 1000.0,
            )
        except Exception as exc:
            job.request_cancel()
            self.cancel(job.task_id)
            _LOGGER.error(
                "无法启动麦克风录音流 error_type=%s",
                type(exc).__name__,
                exc_info=True,
            )
            return
        finally:
            # Drain the ordered begin/cancel pair even when stream startup fails.
            with timed_step("launch:create_send_audio_task"):
                submitted = self._submit_sender(job, loop)

        if not submitted or job.cancelled or job.result_done:
            return
        self.media = RecordingMedia()
        if Config.mute_other_audio:
            with timed_step("launch:mute_all_sessions"):
                self.media.mute()
        if Config.pause_other_audio and not job.cancelled:
            self.media.pause()
        total_ms = (time.perf_counter() - action_start) * 1000.0
        debug_log(f"launch end total={total_ms:.1f}ms", force=total_ms >= SLOW_MS)

    def finish(self) -> None:
        owner = self.channels.capture.recording_id
        if owner is not None:
            self._stop(owner, cancelled=False)

    def cancel(self, owner: str) -> None:
        self._stop(owner, cancelled=True)

    def _stop(self, owner: str, *, cancelled: bool) -> None:
        action_start = time.perf_counter()
        stopped_at = time.time()
        stopped_tick = time.monotonic()
        with self._feedback_lock:
            if self.channels.capture.recording_id != owner:
                return
            # A failed sender can release the job before the queued key-up runs.
            job = self.channels.dictation.current
            if job is None or job.task_id != owner or job.result_done or job.cancelled:
                cancelled = True
            if cancelled:
                self.channels.capture.cancel(owner, stopped_at)
            else:
                # Show before publishing the boundary. Fast results may hide it
                # as soon as the consumer receives the final PCM block.
                if self.channels.loop is not None:
                    with timed_step("finish:overlay_show_transcribing"):
                        emit_status_overlay("show", "transcribing")
                self.channels.capture.finish(
                    owner, stopped_at, stopped_tick=stopped_tick
                )
        label = "cancel" if cancelled else "finish"
        try:
            with timed_step(f"{label}:status_stop"):
                self.status.stop()
            if cancelled or self.channels.loop is None:
                emit_status_overlay("hide")
        finally:
            try:
                self._restore_media(
                    play_stop=not cancelled and self.channels.loop is not None
                )
            finally:
                if Config.only_enable_microphones_when_pressed_record_shortcut:
                    with timed_step(f"{label}:stream_stop"):
                        stream_stop()
        total_ms = (time.perf_counter() - action_start) * 1000.0
        debug_log(f"{label} end total={total_ms:.1f}ms", force=total_ms >= SLOW_MS)

    def _restore_media(self, *, play_stop: bool) -> None:
        media, self.media = self.media, None
        label = "finish" if play_stop else "cancel"
        if media is not None:
            with timed_step(f"{label}:unmute_all_sessions"):
                media.unmute()
        try:
            if play_stop and Config.play_stop_music:
                with timed_step("finish:play_stop_music"):
                    play_music.play_feedback_sound(
                        "stop", Config.stop_music_path, Config.stop_music_volume
                    )
        finally:
            if media is not None and media.paused:
                with timed_step(f"{label}:keyboard_play_pause"):
                    media.resume()

    def signal_abandon(self) -> str | None:
        """Mark cancellation immediately, including during slow COM calls."""
        with self.channels.capture.lock:
            job = self.channels.dictation.current
            if job is not None:
                job.cancel_work()
                return job.task_id
            # Sender failure can release the job before device cleanup runs.
            return self.channels.capture.recording_id

    def restore_abandoned(self, owner: str) -> None:
        if self.channels.capture.active:
            self.cancel(owner)
        else:
            self.status.stop()
            emit_status_overlay("hide")
            self._restore_media(play_stop=False)
        play_music.play_feedback_sound(
            "cancel", Path("assets/SpeechDisambiguation.wav"), "100"
        )
