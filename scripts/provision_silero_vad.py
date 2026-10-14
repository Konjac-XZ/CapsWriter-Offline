"""Download and verify the pinned VAD model during setup, never during recording."""

import os
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.audio.silence_model import MODEL_URL, model_path, verify_model  # noqa: E402


def main() -> int:
    target = model_path()
    try:
        verify_model(target)
        print(f"Silero VAD model verified: {target}")
        return 0
    except (OSError, ValueError):
        pass
    temporary: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(MODEL_URL, timeout=30) as response:
            payload = response.read()
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(payload)
        verify_model(temporary)
        os.replace(temporary, target)
        print(f"Silero VAD model provisioned and verified: {target}")
        return 0
    except Exception as exc:
        print(f"WARNING: VAD provisioning failed; uploads will use full audio: {exc}")
        return 1
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
