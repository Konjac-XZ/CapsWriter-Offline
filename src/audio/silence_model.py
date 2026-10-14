"""Pinned, locally provisioned Silero VAD model (MIT licensed)."""

import hashlib
import sys
from pathlib import Path


MODEL_REVISION = "5cd7945676eb32225748052e2e6a0580e4686a08"
MODEL_SHA256 = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"
MODEL_SIZE = 2_327_524
MODEL_URL = (
    f"https://raw.githubusercontent.com/snakers4/silero-vad/{MODEL_REVISION}"
    "/src/silero_vad/data/silero_vad.onnx"
)


def model_path() -> Path:
    root = (
        Path(sys.executable).parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parents[2]
    )
    return root / "models" / "silero-vad-v6.2.3.onnx"


def verify_model(path: Path) -> None:
    if path.stat().st_size != MODEL_SIZE:
        raise ValueError("Silero VAD model size mismatch")
    if hashlib.sha256(path.read_bytes()).hexdigest() != MODEL_SHA256:
        raise ValueError("Silero VAD model checksum mismatch")
