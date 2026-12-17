"""Drive real Python sender and consumer tasks with deterministic I/O boundaries."""

from __future__ import annotations

import asyncio
import time
from typing import Self
from unittest.mock import AsyncMock

import numpy as np
import pytest

from src.audio import collection, send_audio
from src.pipeline.channels import DictationChannels
from src.pipeline import final_text, recv_result
from src.pipeline.dictation import DictationTask, Phase
from src.provider.domain import TranscriptionResult, TranscriptionTiming
from src.transcribe.events import RecordingMode, TranscriptionEvent
from src.transcribe.streaming import StreamingTranscriptionSession


class Checkpoint:
    """A controllable await inside a fake I/O operation."""

    def __init__(self) -> None:
        self._entered = asyncio.Event()
        self._release = asyncio.Event()
        self.resume()

    def pause(self) -> None:
        self._entered.clear()
        self._release.clear()

    async def wait(self) -> None:
        await asyncio.wait_for(self._entered.wait(), 2)

    def resume(self) -> None:
        self._release.set()

    async def reach(self) -> None:
        self._entered.set()
        await self._release.wait()


class DeliveryTarget:
    """Record user-visible output and optionally pause a preview or rollback."""

    def __init__(self) -> None:
        self.preview = Checkpoint()
        self.rollback = Checkpoint()
        self.released = asyncio.Event()
        self.commit_ok = self.rollback_ok = True
        self.owner: str | None = None
        self.revisions: list[tuple[str, str]] = []
        self.commits: list[tuple[str, str]] = []
        self.cancels: list[str] = []
        self.releases: list[str] = []

    async def begin_or_revise(self, task_id, text, style):
        self.owner = task_id
        self.revisions.append((task_id, text))
        await self.preview.reach()
        return True

    def owns_task(self, task_id):
        return self.owner == task_id

    async def commit(self, task_id, text, *, cancelled):
        self.commits.append((task_id, text))
        if self.commit_ok:
            self.owner = None
        return self.commit_ok

    async def cancel(self, task_id):
        self.cancels.append(task_id)
        await self.rollback.reach()
        if self.rollback_ok:
            self.owner = None
        return self.rollback_ok

    def release_input_target(self, task_id):
        self.releases.append(task_id)
        self.released.set()

    def can_fallback_to_foreground(self, task_id):
        return True

    def take_failed_termination_rollback(self, task_id):
        return False

    def get_tracked_text(self, session_id):
        return None

    def take_committed_session_id(self, task_id):
        return None

    def reset_route_log(self):
        pass


class DictationHarness:
    """Keep one consumer alive across multiple sequential dictations."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        channels: DictationChannels,
        *,
        polish: bool = True,
    ):
        self.channels = channels
        self.session = channels.dictation
        self.delivery = DeliveryTarget()
        self.asr = Checkpoint()
        self.archive = Checkpoint()
        self.polish = Checkpoint()
        self.translate = Checkpoint()
        self.phases: list[tuple[Phase, bool, str]] = []
        self.stats: list[str] = []
        self.history: list[str] = []
        self.archived: list[str] = []
        self.queue: asyncio.Queue[TranscriptionEvent] = channels.queue_out
        self.sender: asyncio.Task[None] | None = None
        self.jobs: list[DictationTask] = []
        for module in (send_audio, recv_result):
            monkeypatch.setattr(
                module, "get_tsf_speech_tip_bridge", lambda: self.delivery
            )
        for module in (send_audio, final_text):
            monkeypatch.setattr(module, "should_polish_text", lambda _: polish)
        monkeypatch.setattr(collection, "open_recording_session", self._open)
        monkeypatch.setattr(send_audio, "prepare_and_archive_recording", self._archive)
        monkeypatch.setattr(final_text, "polish_text", self._polish)
        monkeypatch.setattr(final_text, "translate_text", self._translate)
        monkeypatch.setattr(
            recv_result,
            "type_result",
            lambda *_args, **_kwargs: pytest.fail("unexpected paste"),
        )
        monkeypatch.setattr(recv_result.clipman, "init", pytest.fail)
        monkeypatch.setattr(
            recv_result,
            "record_finalized_text",
            lambda text, *args, **kwargs: self.history.append(text),
        )
        monkeypatch.setattr(
            recv_result,
            "record_input_characters",
            lambda text, **_: self.stats.append(text),
        )
        monkeypatch.setattr(
            "src.keyboard.play_music.play_completion_sound", lambda: None
        )
        monkeypatch.setattr(recv_result.Config, "save_markdown", False)
        monkeypatch.setattr(recv_result.Config, "save_audio", False)
        monkeypatch.setattr(recv_result.Config, "threshold", 0.1)
        monkeypatch.setattr(recv_result.Config, "show_listening_overlay", False)

    async def __aenter__(self) -> Self:
        self._baseline = asyncio.all_tasks()
        self.consumer = asyncio.create_task(
            recv_result.recv_result(self.session, self.queue)
        )
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.consumer.cancel()
        if self.sender is not None and not self.sender.done():
            self.archive.resume()
            self.sender.cancel()
            await asyncio.gather(self.sender, return_exceptions=True)
        with pytest.raises(asyncio.CancelledError):
            await self.consumer
        if exc_type is None:
            assert not self.session.busy
            assert self.queue.empty()
            assert not self.channels.capture.active
            assert all(job.audio_events.empty() for job in self.jobs)
            assert not (asyncio.all_tasks() - self._baseline)

    def start(
        self, mode: RecordingMode, *, cancel_recording: bool = False
    ) -> DictationTask:
        job = self.session.claim(mode)
        assert job is not None
        self.delivery.released.clear()
        capture = self.channels.capture
        now = time.time()
        self.jobs.append(job)
        capture.begin(job, now - 1, loop=asyncio.get_running_loop())
        capture.push(np.zeros((48000, 1), dtype=np.float32), now)
        end = capture.cancel if cancel_recording else capture.finish
        closed = end(job.task_id, now)
        assert closed
        self.sender = asyncio.create_task(
            send_audio.send_audio(job=job, channels=self.channels)
        )
        return job

    async def finish(self):
        assert self.sender is not None
        await asyncio.wait_for(self.sender, 2)
        await asyncio.wait_for(self.queue.join(), 2)

    async def inject(self, *events: TranscriptionEvent):
        for event in events:
            self.queue.put_nowait(event)
        await asyncio.wait_for(self.queue.join(), 2)

    async def _open(self, started_at, machine):
        self.stream = AsyncMock(spec=StreamingTranscriptionSession)
        self.stream.finish.side_effect = self._recognize
        return None, self.stream

    async def _recognize(self):
        await self.asr.reach()
        now = time.time()
        return TranscriptionResult.success(
            "raw", TranscriptionTiming(now - 1, now, now)
        )

    async def _archive(self, *, job, **kwargs):
        assert self.session.current is job
        self.archived.append(job.task_id)
        await self.archive.reach()

    async def _polish(self, text, **kwargs):
        self._record_request(text)
        await self.polish.reach()
        return "polished"

    async def _translate(self, text, **kwargs):
        self._record_request(text)
        await self.translate.reach()
        return "translated"

    def _record_request(self, text):
        job = self.session.current
        assert job is not None
        self.phases.append((job.phase, job.processor is asyncio.current_task(), text))
