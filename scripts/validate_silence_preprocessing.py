"""Offline model validation and warm latency measurements using a WAV/MP3 fixture."""

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.audio.recording_decode import decode_recording  # noqa: E402
from src.audio.silence import DetectionStatus, prepare_audio  # noqa: E402
from src.audio.silence_model import MODEL_REVISION, MODEL_SHA256  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    rate = 48000
    source = decode_recording(args.audio)
    phrase = source[: rate * 8]
    if not len(phrase):
        raise ValueError("The speech fixture is empty")
    sequence = np.concatenate((phrase, np.zeros((rate * 10, 1), np.float32), phrase))
    initial = prepare_audio(sequence, rate, trim_enabled=True)
    assert initial.status is DetectionStatus.SPEECH, initial.error
    assert initial.changed, "Inserted ten-second pause was not shortened"
    np.testing.assert_array_equal(
        initial.audio,
        np.concatenate([sequence[start:end] for start, end in initial.retained_ranges]),
    )
    unchanged = prepare_audio(sequence, rate, trim_enabled=False)
    assert unchanged.status is DetectionStatus.SPEECH
    assert unchanged.audio is sequence
    quiet = prepare_audio(sequence * np.float32(0.1), rate, trim_enabled=True)
    assert quiet.status is DetectionStatus.SPEECH, quiet.error
    no_speech = prepare_audio(
        np.zeros((rate * 5, 1), np.float32), rate, trim_enabled=True
    )
    assert no_speech.status is DetectionStatus.NO_SPEECH, no_speech.error
    benchmarks = []
    for seconds in (30, 120, 300):
        audio = np.tile(sequence, (math.ceil(seconds * rate / len(sequence)), 1))[
            : seconds * rate
        ]
        runs = [prepare_audio(audio, rate, trim_enabled=True) for _ in range(3)]
        assert all(run.status is DetectionStatus.SPEECH for run in runs)
        benchmarks.append(
            {
                "recording_seconds": seconds,
                "warm_processing_ms": [round(run.processing_ms, 1) for run in runs],
                "median_processing_ms": round(
                    statistics.median(run.processing_ms for run in runs), 1
                ),
                "submitted_duration_seconds": runs[-1].submitted_duration_seconds,
            }
        )
    report = {
        "fixture": str(args.audio.resolve()),
        "model_revision": MODEL_REVISION,
        "model_sha256": MODEL_SHA256,
        "speech_with_inserted_pause": initial.diagnostics(),
        "quiet_speech_detected": quiet.status.value,
        "silence_detected": no_speech.status.value,
        "retained_samples_equal_source": True,
        "benchmarks": benchmarks,
        "limitations": "Offline fixture validation; no live ASR or human speech-boundary/punctuation assessment.",
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
