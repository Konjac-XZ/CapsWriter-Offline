import asyncio
import io
import os
import tempfile
import threading
import unittest
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

from src.audio import control_requests, recording_archive, retry_cache
from src.audio import upload as audio_upload
from src.pipeline.dictation import DictationTask
from src.transcribe.events import RecordingMode
from src.transcribe.openai import openai_transcribe_audio


class RetryCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = mock.patch.object(retry_cache, "RECORDINGS_DIR", Path(temp.name))
        root.start()
        self.addCleanup(root.stop)

    def test_failed_index_update_does_not_enable_legacy_retry_after_restart(self):
        old = retry_cache.RECORDINGS_DIR / "20260110T000000.000000Z_old.wav"
        old.write_bytes(b"old")
        with (
            mock.patch.object(retry_cache, "_unavailable_index", None),
            mock.patch.object(
                retry_cache, "_atomic_write", side_effect=OSError("disk full")
            ),
        ):
            retry_cache.reserve_latest_recording("new", 100, RecordingMode.TRANSLATE)
            self.assertIsNone(retry_cache.get_latest_recording())
        self.assertIsNone(retry_cache.get_latest_recording())
        self.assertTrue(old.exists())

    def test_latest_archive_skips_unusable_newer_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            original = root / "20260110T000000.000000Z_task.wav"
            original.write_bytes(b"audio")
            (root / "20260111T000000.000000Z_task.trimmed.wav").write_bytes(b"audio")
            (root / "20260112T000000.000000Z_task.wav").touch()
            (root / "20260113T000000.000000Z_task.wav").mkdir()

            with mock.patch.object(retry_cache, "RECORDINGS_DIR", root):
                self.assertEqual(retry_cache.get_latest_audio_path(), original)

    def test_latest_wav_levels_are_rms_and_peak_dbfs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            recordings_dir = Path(temp_dir) / "Recordings"
            recordings_dir.mkdir()
            recording = recordings_dir / "20260110T000000.000000Z_task.wav"
            samples = np.array([0, 16384, -16384, 32767], dtype="<i2")
            with wave.open(str(recording), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(48_000)
                output.writeframes(samples.tobytes())

            with mock.patch.object(retry_cache, "RECORDINGS_DIR", recordings_dir):
                levels = retry_cache.get_latest_audio_levels()

            self.assertIsNotNone(levels)
            average_dbfs, peak_dbfs = levels or (0.0, 0.0)
            expected_rms = np.sqrt(np.mean(np.square(samples.astype(np.float64))))
            self.assertAlmostEqual(
                average_dbfs, 20.0 * np.log10(expected_rms / 32768.0)
            )
            self.assertAlmostEqual(peak_dbfs, 20.0 * np.log10(32767.0 / 32768.0))

    def test_latest_mp3_levels_are_cached_by_file_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            recordings_dir = Path(temp_dir) / "Recordings"
            recordings_dir.mkdir()
            recording = recordings_dir / "20260110T000000.000000Z_task.mp3"
            recording.write_bytes(b"audio")
            completed = mock.Mock(
                returncode=0,
                stderr="mean_volume: -21.5 dB\nmax_volume: -2.0 dB\n",
            )
            with (
                mock.patch.object(retry_cache, "RECORDINGS_DIR", recordings_dir),
                mock.patch.object(retry_cache.shutil, "which", return_value="ffmpeg"),
                mock.patch.object(
                    retry_cache.subprocess, "run", return_value=completed
                ) as run,
            ):
                self.assertEqual(retry_cache.get_latest_audio_levels(), (-21.5, -2.0))
                self.assertEqual(retry_cache.get_latest_audio_levels(), (-21.5, -2.0))

            run.assert_called_once()

    def test_claim_retry_request_only_allows_one_claim_per_request(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            claim_dir = Path(temp_dir) / "claims"
            with mock.patch.object(retry_cache, "RETRY_CLAIM_DIR", claim_dir):
                self.assertEqual(
                    retry_cache.claim_retry_request(123).state,
                    retry_cache.RetryClaimState.CLAIMED,
                )
                self.assertEqual(
                    retry_cache.claim_retry_request(123).state,
                    retry_cache.RetryClaimState.ALREADY_CLAIMED,
                )
                self.assertEqual(
                    retry_cache.claim_retry_request(456).state,
                    retry_cache.RetryClaimState.CLAIMED,
                )

    def test_claim_retry_request_rejects_empty_request_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            claim_dir = Path(temp_dir) / "claims"
            with mock.patch.object(retry_cache, "RETRY_CLAIM_DIR", claim_dir):
                self.assertEqual(
                    retry_cache.claim_retry_request(None).state,
                    retry_cache.RetryClaimState.INVALID,
                )
                self.assertFalse(claim_dir.exists())

    def test_retry_request_read_distinguishes_absent_from_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            request_path = Path(temp_dir) / "request.json"
            with mock.patch.object(retry_cache, "RETRY_REQUEST_PATH", request_path):
                self.assertEqual(
                    retry_cache.read_retry_request().state,
                    retry_cache.RetryRequestReadState.ABSENT,
                )
                request_path.write_text("not-json", encoding="utf-8")
                result = retry_cache.read_retry_request()
                self.assertEqual(result.state, retry_cache.RetryRequestReadState.ERROR)
                self.assertIsNotNone(result.event_id)

    def test_retry_claim_reports_io_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            claim_dir = Path(temp_dir) / "not-a-directory"
            claim_dir.write_text("occupied", encoding="utf-8")
            with mock.patch.object(retry_cache, "RETRY_CLAIM_DIR", claim_dir):
                result = retry_cache.claim_retry_request(123)
            self.assertEqual(result.state, retry_cache.RetryClaimState.ERROR)
            self.assertIsNotNone(result.event_id)

    def test_recordings_are_retained_and_latest_is_selected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            recordings_dir = Path(temp_dir) / "Recordings"
            legacy_dir = Path(temp_dir) / "legacy"
            with (
                mock.patch.object(retry_cache, "RECORDINGS_DIR", recordings_dir),
                mock.patch.object(retry_cache, "RETRY_AUDIO_DIR", legacy_dir),
                mock.patch.object(retry_cache, "_schedule_recording_retention"),
            ):
                first = retry_cache.write_recording_archive(
                    b"first", "audio/mpeg", task_id="c1", recorded_at=10.0
                )
                second = retry_cache.write_recording_archive(
                    b"second", "audio/mpeg", task_id="c2", recorded_at=11.0
                )

                self.assertTrue(first.exists())
                self.assertTrue(second.exists())
                self.assertNotEqual(first, second)
                self.assertEqual(retry_cache.get_latest_audio_path(), second)
                self.assertEqual(second.read_bytes(), b"second")
                self.assertEqual(len(list(recordings_dir.glob("*.mp3"))), 2)

    def test_recording_archive_schedules_retention_without_waiting(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rescanned = threading.Event()
        scanned: list[Path] = []

        def slow_retention(directory: Path) -> bool:
            scanned.append(directory)
            if len(scanned) == 1:
                started.set()
                release.wait(timeout=5)
            else:
                rescanned.set()
            return True

        with tempfile.TemporaryDirectory() as temp_dir:
            recordings_dir = Path(temp_dir)
            with (
                mock.patch.object(retry_cache, "RECORDINGS_DIR", recordings_dir),
                mock.patch.object(
                    retry_cache, "cleanup_recording_retention", slow_retention
                ),
            ):
                try:
                    original = retry_cache.write_recording_archive(
                        b"first", "audio/mpeg", task_id="one", recorded_at=10.0
                    )
                    self.assertTrue(started.wait(timeout=5))
                    second = retry_cache.write_recording_archive(
                        b"second", "audio/mpeg", task_id="two", recorded_at=11.0
                    )
                    trimmed = retry_cache.write_optional_trimmed_recording(
                        original, b"trimmed", "audio/mpeg"
                    )
                    self.assertEqual(second.read_bytes(), b"second")
                    self.assertEqual(trimmed.read_bytes(), b"trimmed")
                    self.assertEqual(scanned, [recordings_dir])
                finally:
                    release.set()
                self.assertTrue(rescanned.wait(timeout=5))
                self.assertEqual(scanned, [recordings_dir, recordings_dir])

    def test_latest_audio_falls_back_to_legacy_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            recordings_dir = Path(temp_dir) / "Recordings"
            legacy_dir = Path(temp_dir) / "legacy"
            legacy_dir.mkdir()
            legacy = legacy_dir / "latest.mp3"
            legacy.write_bytes(b"legacy")
            with (
                mock.patch.object(retry_cache, "RECORDINGS_DIR", recordings_dir),
                mock.patch.object(retry_cache, "RETRY_AUDIO_DIR", legacy_dir),
            ):
                self.assertEqual(retry_cache.get_latest_audio_path(), legacy)

    def test_retention_expires_then_removes_oldest_to_low_water(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            expired = root / "20260101T000000.000000Z_expired.mp3"
            oldest = root / "20260109T000000.000000Z_oldest.mp3"
            newest = root / "20260110T000000.000000Z_newest.mp3"
            for path in (expired, oldest, newest):
                path.write_bytes(b"1234")
            for path, timestamp in (
                (expired, datetime(2026, 1, 1, tzinfo=UTC).timestamp()),
                (oldest, datetime(2026, 1, 9, tzinfo=UTC).timestamp()),
                (newest, datetime(2026, 1, 10, tzinfo=UTC).timestamp()),
            ):
                os.utime(path, (timestamp, timestamp))

            self.assertTrue(
                retry_cache.cleanup_recording_retention(
                    root,
                    now=datetime(2026, 1, 10, tzinfo=UTC),
                    max_age=timedelta(days=7),
                    max_bytes=6,
                    low_water_bytes=4,
                )
            )
            self.assertFalse(expired.exists())
            self.assertFalse(oldest.exists())
            self.assertTrue(newest.exists())

    def test_retention_preserves_unknown_files_and_reports_unsatisfied(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            recording = root / "20260110T000000.000000Z_task.mp3"
            unknown = root / "notes.txt"
            recording.write_bytes(b"1234")
            unknown.write_bytes(b"x" * 20)

            self.assertFalse(
                retry_cache.cleanup_recording_retention(
                    root,
                    now=datetime(2026, 1, 10, tzinfo=UTC),
                    max_age=timedelta(days=7),
                    max_bytes=10,
                    low_water_bytes=8,
                )
            )
            self.assertFalse(recording.exists())
            self.assertTrue(unknown.exists())

    def test_retention_removes_only_expired_atomic_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            stale = root / ".20260101T000000.000000Z_task.mp3.1.tmp"
            fresh = root / ".20260110T000000.000000Z_task.mp3.2.tmp"
            stale.write_bytes(b"stale")
            fresh.write_bytes(b"fresh")
            old = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
            current = datetime(2026, 1, 10, tzinfo=UTC).timestamp()
            os.utime(stale, (old, old))
            os.utime(fresh, (current, current))

            self.assertTrue(
                retry_cache.cleanup_recording_retention(
                    root,
                    now=datetime(2026, 1, 10, tzinfo=UTC),
                    max_age=timedelta(days=7),
                )
            )
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())

    def test_recording_archive_falls_back_to_single_wav(self) -> None:
        async def fake_payload(*_args):
            return io.BytesIO(b"wav"), "audio/wav", 0.0, 48000, 1

        with (
            mock.patch.object(audio_upload, "make_audio_payload", fake_payload),
            mock.patch.object(recording_archive, "write_recording_archive") as write,
            mock.patch.object(recording_archive, "log_event") as log,
        ):
            result = asyncio.run(
                recording_archive.prepare_and_archive_recording(
                    audio_concat=np.ones((1, 1), dtype=np.float32),
                    job=DictationTask("fallback", RecordingMode.POLISH),
                    time_start=1.0,
                )
            )

        self.assertEqual((result.data, result.mime), (b"wav", "audio/wav"))
        write.assert_called_once_with(
            b"wav", "audio/wav", task_id="fallback", recorded_at=1.0
        )
        self.assertEqual(log.call_args.args[2], "recording.mp3_fallback")

    def test_recording_archive_write_does_not_block_event_loop(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def slow_archive(*_args, **_kwargs) -> None:
            started.set()
            release.wait(timeout=1.0)

        async def run_case() -> None:
            task = asyncio.create_task(
                recording_archive.prepare_and_archive_recording(
                    audio_concat=np.zeros((1, 1), dtype=np.float32),
                    job=DictationTask("worker", RecordingMode.POLISH),
                    time_start=0.0,
                )
            )
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.001)
            self.assertTrue(started.is_set())
            self.assertFalse(task.done())
            # Reaching this line while the worker is waiting proves that the
            # event-loop thread remains free to process other work.
            release.set()
            await task

        async def fake_payload(*_args):
            return io.BytesIO(b"mp3"), "audio/mpeg", 0.0, 16000, 1

        with (
            mock.patch.object(audio_upload, "make_audio_payload", fake_payload),
            mock.patch.object(
                recording_archive, "write_recording_archive", side_effect=slow_archive
            ),
        ):
            asyncio.run(run_case())

    def test_ffmpeg_input_encoding_does_not_mutate_recording(self) -> None:
        audio = np.array([[np.nan], [np.inf], [-np.inf], [2.0]], dtype=np.float32)
        original = audio.copy()

        encoded = openai_transcribe_audio._sanitized_f32_bytes(audio)

        np.testing.assert_equal(audio, original)
        np.testing.assert_equal(
            np.frombuffer(encoded, dtype=np.float32).reshape(-1, 1),
            np.array([[0.0], [1.0], [-1.0], [1.0]], dtype=np.float32),
        )


class ControlRequestsTest(unittest.TestCase):
    def test_claim_clear_history_request_only_allows_one_claim_per_request(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            claim_dir = Path(temp_dir) / "claims"
            with mock.patch.object(
                control_requests, "CLEAR_HISTORY_CLAIM_DIR", claim_dir
            ):
                self.assertEqual(
                    control_requests.claim_clear_history_request(123).state,
                    control_requests.RequestClaimState.CLAIMED,
                )
                self.assertEqual(
                    control_requests.claim_clear_history_request(123).state,
                    control_requests.RequestClaimState.ALREADY_CLAIMED,
                )
                self.assertEqual(
                    control_requests.claim_clear_history_request(456).state,
                    control_requests.RequestClaimState.CLAIMED,
                )

    def test_claim_clear_history_request_rejects_empty_request_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            claim_dir = Path(temp_dir) / "claims"
            with mock.patch.object(
                control_requests, "CLEAR_HISTORY_CLAIM_DIR", claim_dir
            ):
                self.assertEqual(
                    control_requests.claim_clear_history_request(None).state,
                    control_requests.RequestClaimState.INVALID,
                )
                self.assertFalse(claim_dir.exists())

    def test_control_request_read_distinguishes_absent_from_invalid_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            request_path = Path(temp_dir) / "clear.json"
            with mock.patch.object(
                control_requests, "CLEAR_HISTORY_REQUEST_PATH", request_path
            ):
                self.assertEqual(
                    control_requests.read_clear_history_request().state,
                    control_requests.RequestReadState.ABSENT,
                )
                request_path.write_text("[]", encoding="utf-8")
                result = control_requests.read_clear_history_request()
                self.assertEqual(result.state, control_requests.RequestReadState.ERROR)
                self.assertIsNotNone(result.event_id)


if __name__ == "__main__":
    unittest.main()
