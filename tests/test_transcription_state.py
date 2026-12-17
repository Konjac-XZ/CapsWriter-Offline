import asyncio

from src.pipeline.dictation import DictationTask
from src.pipeline.transcription_state import (
    TranscriptionTaskMachine,
    TranscriptionTaskState,
)
from src.provider.domain import (
    RevisionStability,
    TranscriptionResult,
    TranscriptionRevision,
    TranscriptionTiming,
)
from src.transcribe.events import (
    RecordingMode,
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)


def test_task_machine_emits_revisions_then_exactly_one_terminal():
    async def scenario():
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine(
            DictationTask("task", RecordingMode.POLISH), queue
        )
        await machine.begin()
        await machine.emit_revision(
            TranscriptionRevision("one", RevisionStability.APPEND_ONLY, 10.5)
        )
        now = 11.0
        assert await machine.emit_result(
            TranscriptionResult.success("one two", TranscriptionTiming(now, now, now)),
            recording_stopped_at=now,
            audio_duration_seconds=2.5,
            submitted_audio_duration_seconds=1.5,
        )
        assert not await machine.emit_result(
            TranscriptionResult.empty(TranscriptionTiming(now, now, now))
        )
        assert isinstance(await queue.get(), TranscriptionRevisionEvent)
        final = await queue.get()
        assert isinstance(final, TranscriptionFinalEvent)
        assert final.recording_stopped_at == now
        assert final.audio_duration_seconds == 2.5
        assert final.submitted_audio_duration_seconds == 1.5
        assert final.first_text_at == 10.5
        assert queue.empty()
        assert machine.state is TranscriptionTaskState.SUCCEEDED

    asyncio.run(scenario())


def test_append_only_contract_downgrades_non_prefix_revision():
    async def scenario():
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine(
            DictationTask("task", RecordingMode.POLISH), queue
        )
        await machine.begin()
        await machine.emit_revision(
            TranscriptionRevision("prefix", RevisionStability.APPEND_ONLY)
        )
        await machine.emit_revision(
            TranscriptionRevision("replacement", RevisionStability.APPEND_ONLY)
        )
        await queue.get()
        event = await queue.get()
        assert event.revision is not None
        assert event.revision.stability is RevisionStability.REVISABLE

    asyncio.run(scenario())


def test_file_fallback_discards_first_text_time_from_failed_stream():
    async def scenario():
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine(
            DictationTask("task", RecordingMode.POLISH), queue
        )
        await machine.begin()
        await machine.emit_revision(
            TranscriptionRevision("stream", RevisionStability.REVISABLE, 10.0)
        )
        await machine.begin_fallback()
        await machine.emit_result(
            TranscriptionResult.success(
                "file result",
                TranscriptionTiming(11.0, 12.0, 13.0),
            )
        )
        await queue.get()
        final = await queue.get()
        assert isinstance(final, TranscriptionFinalEvent)
        assert final.first_text_at == 13.0

    asyncio.run(scenario())


def test_translation_mode_survives_transcription_event():
    async def scenario():
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine(
            DictationTask("task", RecordingMode.TRANSLATE), queue
        )
        await machine.begin()
        await machine.emit_result(
            TranscriptionResult.success("你好", TranscriptionTiming(1.0, 2.0, 3.0))
        )
        event = await queue.get()
        assert isinstance(event, TranscriptionFinalEvent)
        assert event.recording_mode is RecordingMode.TRANSLATE

    asyncio.run(scenario())


def test_late_live_revision_cannot_change_file_fallback_preview_or_timing():
    async def run():
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine(
            DictationTask("job", RecordingMode.POLISH), queue
        )
        await machine.begin()
        await machine.emit_live_revision(
            TranscriptionRevision("live", RevisionStability.REVISABLE, 1)
        )
        await machine.begin_fallback()
        await machine.emit_live_revision(
            TranscriptionRevision("late", RevisionStability.REVISABLE, 2)
        )
        await machine.emit_revision(
            TranscriptionRevision("file", RevisionStability.APPEND_ONLY, 4)
        )
        await machine.emit_result(
            TranscriptionResult.success("file final", TranscriptionTiming(0, 3, 5))
        )
        first, second, final = [queue.get_nowait() for _ in range(3)]
        assert [first.revision.text, second.revision.text] == ["live", "file"]
        # The UI has seen the live prefix, so a different prefix must replace it.
        assert second.revision.stability is RevisionStability.REVISABLE
        assert final.first_text_at == 4 and queue.empty()

    asyncio.run(run())
