import asyncio

import pytest

from src.pipeline.dictation import DictationTask, Phase
from src.pipeline.text_stage import TextStage
from src.transcribe.events import RecordingMode


@pytest.mark.parametrize("phase", [Phase.POLISHING, Phase.TRANSLATING])
@pytest.mark.parametrize("outcome", ["success", "failure", "abandon"])
def test_text_stage_owns_child_and_drains_preview_before_return(phase, outcome):
    job = DictationTask("task", RecordingMode.TRANSLATE)
    job.start_recognition()

    async def run():
        applied = []
        entered = asyncio.Event()
        closed = asyncio.Event()

        async def revise(text):
            entered.set()
            try:
                if outcome != "success":
                    await asyncio.Future()
                await asyncio.sleep(0)
                applied.append(text)
            finally:
                closed.set()

        stage = TextStage(job, phase, revise)

        async def provider(on_text):
            assert job.processor is asyncio.current_task()
            assert job.phase is phase
            stage.mark_started()
            await on_text("draft")
            await entered.wait()
            if outcome == "abandon":
                job.request_cancel()
                raise asyncio.CancelledError()
            if outcome == "failure":
                raise ValueError("failed")
            await on_text("final")
            return "final"

        if outcome == "success":
            assert await stage.run(provider) == "final"
            assert applied[-1] == "final"
        else:
            with pytest.raises(
                ValueError if outcome == "failure" else asyncio.CancelledError
            ):
                await stage.run(provider)
            assert not applied
        assert closed.is_set() and job.processor is None
        assert stage.started_at is not None
        assert stage.first_text_at is not None
        assert stage.completed_at is not None
        assert stage.started_at <= stage.first_text_at <= stage.completed_at

    asyncio.run(asyncio.wait_for(run(), 2))


def test_cancel_before_processing_never_starts_provider():
    job = DictationTask("task", RecordingMode.POLISH)
    job.request_cancel()

    async def unexpected(*_args):
        pytest.fail("Cancelled task must not start a request or update previews")

    stage = TextStage(job, Phase.POLISHING, unexpected)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(stage.run(unexpected))
    assert job.processor is None


def test_provider_self_cancellation_is_a_recoverable_stage_error():
    async def run():
        job = DictationTask("task", RecordingMode.POLISH, retry=True)

        async def provider(_):
            raise asyncio.CancelledError()

        async def revise(_):
            pytest.fail("unexpected preview")

        stage = TextStage(job, Phase.POLISHING, revise)
        with pytest.raises(RuntimeError, match="cancelled"):
            await stage.run(provider)
        assert not job.cancelled
        assert job.processor is None

    asyncio.run(run())
