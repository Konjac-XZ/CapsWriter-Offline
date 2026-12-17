import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from src.audio import recording_archive, rename_audio, retry_cache
from src.audio import upload as audio_upload
from src.gui_api import service
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode


def test_archive_keeps_both_versions_and_playback_prefers_trimmed(
    channels, monkeypatch, tmp_path
):
    monkeypatch.setattr(retry_cache, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(retry_cache, "_schedule_recording_retention", Mock())
    full = retry_cache.write_recording_archive(
        b"full", "audio/mpeg", task_id="test", recorded_at=1.0
    )
    shortened = retry_cache.write_recording_archive(
        b"trimmed", "audio/mpeg", task_id="test", recorded_at=1.0, trimmed=True
    )
    assert full != shortened
    assert full.read_bytes() == b"full"
    assert shortened.read_bytes() == b"trimmed"
    assert retry_cache.get_latest_audio_path() == full
    assert retry_cache.get_latest_playback_path() == shortened
    response = asyncio.run(service._dispatch_command(channels, "get_latest_audio", {}))
    assert response == {"path": str(shortened)}


def test_latest_untrimmed_recording_does_not_play_an_older_trimmed_one(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(retry_cache, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(retry_cache, "_schedule_recording_retention", Mock())
    retry_cache.write_recording_archive(
        b"old", "audio/mpeg", task_id="old", recorded_at=1.0
    )
    retry_cache.write_recording_archive(
        b"trimmed", "audio/mpeg", task_id="old", recorded_at=1.0, trimmed=True
    )
    latest = retry_cache.write_recording_archive(
        b"new", "audio/wav", task_id="new", recorded_at=2.0
    )
    assert retry_cache.get_latest_playback_path() == latest
    assert retry_cache.get_latest_audio_path() == latest


def test_missing_or_empty_trimmed_file_plays_full_recording(monkeypatch, tmp_path):
    monkeypatch.setattr(
        retry_cache, "get_latest_audio_path", lambda: tmp_path / "full.wav"
    )
    (tmp_path / "full.trimmed.mp3").write_bytes(b"")
    assert retry_cache.get_latest_playback_path() == tmp_path / "full.wav"


def test_retention_recognizes_trimmed_files_and_atomic_temporary_files(tmp_path):
    now = datetime(2026, 10, 13, tzinfo=UTC)
    for name in (
        "20260101T000000.000000Z_test.mp3",
        "20260101T000000.000000Z_test.trimmed.mp3",
        ".20260101T000000.000000Z_test.trimmed.mp3.123.tmp",
    ):
        path = tmp_path / name
        path.write_bytes(b"old")
        expired = (now - timedelta(days=8)).timestamp()
        os.utime(path, (expired, expired))
    unrelated = tmp_path / "user.trimmed.mp3"
    unrelated.write_bytes(b"keep")
    assert retry_cache.cleanup_recording_retention(tmp_path, now=now)
    assert list(tmp_path.iterdir()) == [unrelated]


def test_optional_full_and_trimmed_files_are_renamed_together(monkeypatch, tmp_path):
    original = tmp_path / "temporary.wav"
    original.write_bytes(b"full")
    trimmed = retry_cache.write_optional_trimmed_recording(
        original, b"short", "audio/mpeg"
    )
    playback = rename_audio.rename_audio(original, "recognized text", 1.0)
    assert playback is not None and playback.stem.endswith(".trimmed")
    assert playback.read_bytes() == b"short"
    full = playback.with_name(playback.stem.removesuffix(".trimmed") + ".wav")
    assert full.read_bytes() == b"full"
    assert not original.exists() and not trimmed.exists()


def test_optional_saved_recording_gets_shortened_copy(monkeypatch, tmp_path):
    original = tmp_path / "saved.wav"
    original.write_bytes(b"full")
    job = DictationTask("test", RecordingMode.POLISH)
    job.saved_audio_path = original
    store = Mock()
    monkeypatch.setattr(recording_archive, "write_recording_archive", store)
    asyncio.run(
        recording_archive.persist_trimmed_recording(
            audio_upload.EncodedAudio(b"short", "audio/mpeg", 1.0, 16000, 1), job, 1.0
        )
    )
    store.assert_called_once_with(
        b"short", "audio/mpeg", task_id="test", recorded_at=1.0, trimmed=True
    )
    assert (tmp_path / "saved.trimmed.mp3").read_bytes() == b"short"
    assert original.read_bytes() == b"full"


def test_trimmed_archive_failure_does_not_prevent_optional_copy(monkeypatch, tmp_path):
    original = tmp_path / "saved.wav"
    original.write_bytes(b"full")
    monkeypatch.setattr(
        recording_archive,
        "write_recording_archive",
        Mock(side_effect=OSError("disk full")),
    )
    recording_archive._store_trimmed_recording(
        b"short",
        "audio/mpeg",
        task_id="test",
        recorded_at=1.0,
        optional_original=original,
    )
    assert original.read_bytes() == b"full"
    assert (tmp_path / "saved.trimmed.mp3").read_bytes() == b"short"


def test_size_retention_removes_full_and_trimmed_as_a_pair(tmp_path):
    for name in (
        "20260101T000000.000000Z_test.mp3",
        "20260101T000000.000000Z_test.trimmed.mp3",
    ):
        (tmp_path / name).write_bytes(b"1234")
    assert retry_cache.cleanup_recording_retention(
        tmp_path, max_bytes=7, low_water_bytes=4
    )
    assert not list(tmp_path.iterdir())
