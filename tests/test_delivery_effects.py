"""Ordering, responsiveness and durability after confirmed input."""

import asyncio
import threading

import pytest

from src.pipeline import recv_result
from src.polish import history
from src.transcribe.events import RecordingMode
from tests.support.dictation import DictationHarness


@pytest.mark.parametrize("slow", ["stats", "history", "rename"])
def test_slow_storage_allows_next_input_and_drains_once_in_order(
    channels, monkeypatch, tmp_path, slow
):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def block(name):
        calls.append(name)
        if name == slow and not entered.is_set():
            entered.set()
            assert release.wait(3)

    def rename(path, text, started_at):
        block("rename")
        return path.with_suffix(".saved")

    def stage(*args, **kwargs):
        calls.append("stage")
        return lambda: block("history")

    async def run():
        async with DictationHarness(monkeypatch, channels) as h, asyncio.timeout(5):
            monkeypatch.setattr(
                recv_result, "record_input_characters", lambda *a, **kw: block("stats")
            )
            monkeypatch.setattr(recv_result, "record_finalized_text", stage)
            monkeypatch.setattr(recv_result, "rename_audio", rename)
            monkeypatch.setattr(
                recv_result, "write_md", lambda text, when, path: calls.append(path)
            )
            monkeypatch.setattr(recv_result.Config, "save_markdown", True)
            h.archive.pause()
            try:
                first = h.start(RecordingMode.POLISH)
                h.asr.pause()
                await h.archive.wait()
                first.saved_audio_path = tmp_path / "first.wav"
                monkeypatch.setattr(recv_result.Config, "save_audio", True)
                h.archive.resume()
                h.asr.resume()
                await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), 1.5)
                assert entered.is_set()
                assert h.sender
                await h.sender
                assert not h.session.busy and h.session.latest.text == "polished"
                monkeypatch.setattr(recv_result.Config, "save_audio", False)
                second = h.start(RecordingMode.TRANSLATE)
                await asyncio.wait_for(h.delivery.released.wait(), 1)
                assert second.result_done and h.session.latest.text == "translated"
                assert calls.count("stage") == 1
                assert calls.count("stats") <= 1
            finally:
                release.set()
                h.archive.resume()
                h.asr.resume()
            await h.finish()
            assert calls.count("history") == calls.count("rename") == 1
            assert calls.count("stats") == 2
            assert calls.index(tmp_path / "first.saved") < calls.index(None)
            assert len(h.delivery.commits) == 2

    asyncio.run(run())


def test_delayed_history_save_cannot_undo_an_edit_or_clear(monkeypatch):
    monkeypatch.setattr(history, "_history_loaded", True)
    monkeypatch.setattr(history, "_finalized_history", [])
    monkeypatch.setattr(history, "_asr_history_settings", lambda: (False, 0))
    monkeypatch.setattr(history, "_cfg", lambda: {"history": {"enabled": True}})
    saved = []

    def save(items):
        saved.append([item.current_text for item in items])
        return True

    monkeypatch.setattr(history, "save_finalized_history", save)
    persist = history.record_finalized_text("first", "s", defer_save=True)
    assert persist and history.get_finalized_history() == ["first"] and not saved
    assert history.update_finalized_text("s", "edited")
    persist()
    assert saved[-1] == ["edited"]
    second = history.record_finalized_text("second", defer_save=True)
    assert second and history.clear_finalized_history() == 2
    second()
    assert saved[-1] == []


def test_real_sqlite_lock_cannot_block_the_next_delivery(
    channels, monkeypatch, tmp_path
):
    from src.infra import daily_input_stats, state_db

    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "effects.db")
    monkeypatch.setattr(daily_input_stats, "_migrate_legacy_daily_input", lambda: None)
    monkeypatch.setattr(daily_input_stats, "_last_known_counts", {})
    entered = threading.Event()
    threads = []

    def count(*args, **kwargs):
        threads.append(threading.get_ident())
        entered.set()
        return daily_input_stats.record_input_characters(*args, **kwargs)

    async def run():
        h = DictationHarness(monkeypatch, channels)
        monkeypatch.setattr(recv_result, "record_input_characters", count)
        monkeypatch.setattr(recv_result, "gui_event", lambda *a, **kw: None)
        async with h, asyncio.timeout(6):
            with state_db.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    first = h.start(RecordingMode.POLISH)
                    assert await asyncio.to_thread(entered.wait, 2)
                    assert len(threads) == 1 and threads[0] != threading.get_ident()
                    assert first.result_done and not h.session.busy
                    second = h.start(RecordingMode.TRANSLATE)
                    await asyncio.wait_for(h.delivery.released.wait(), 1)
                    assert second.result_done and len(h.delivery.commits) == 2
                    assert len(threads) == 1
                finally:
                    db.rollback()
                await h.finish()
                assert (
                    db.execute(
                        "SELECT character_count FROM daily_input_stats"
                    ).fetchone()[0]
                    == 2
                )
                assert len(threads) == 2

    asyncio.run(run())


def test_consumer_cancel_after_commit_finishes_staging_and_writes(
    channels, monkeypatch
):
    entered, release = threading.Event(), threading.Event()
    persisted = []

    def stage(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return lambda: persisted.append(args[0])

    async def run():
        async with DictationHarness(monkeypatch, channels) as h, asyncio.timeout(4):
            monkeypatch.setattr(recv_result, "record_finalized_text", stage)
            job = h.start(RecordingMode.POLISH)
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                h.consumer.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            await h.finish()
            assert job.result_done and h.session.latest.text == "polished"
            assert h.stats == persisted == ["polished"]

    asyncio.run(run())
