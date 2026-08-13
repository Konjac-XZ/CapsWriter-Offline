import asyncio
import time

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
    TranscriptionFinalEvent,
    TranscriptionRevisionEvent,
)


def test_task_machine_emits_revisions_then_exactly_one_terminal():
    async def scenario():
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine("task", queue)
        await machine.begin()
        await machine.emit_revision(
            TranscriptionRevision("one", RevisionStability.APPEND_ONLY)
        )
        now = time.time()
        assert await machine.emit_result(
            TranscriptionResult.success("one two", TranscriptionTiming(now, now, now)),
            recording_stopped_at=now,
        )
        assert not await machine.emit_result(
            TranscriptionResult.empty(TranscriptionTiming(now, now, now))
        )
        assert isinstance(await queue.get(), TranscriptionRevisionEvent)
        final = await queue.get()
        assert isinstance(final, TranscriptionFinalEvent)
        assert final.recording_stopped_at == now
        assert queue.empty()
        assert machine.state is TranscriptionTaskState.SUCCEEDED

    asyncio.run(scenario())


def test_append_only_contract_downgrades_non_prefix_revision():
    async def scenario():
        queue = asyncio.Queue()
        machine = TranscriptionTaskMachine("task", queue)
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
