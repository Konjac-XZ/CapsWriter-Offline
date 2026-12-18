from __future__ import annotations

import hashlib
import logging
import tempfile
import threading
from pathlib import Path

import yaml

from src.infra.user_lexicon import _lexicon_path, parse_words

_LOGGER = logging.getLogger("capswriter.gui_api.lexicon")
_write_lock = threading.Lock()


def _read_file(path: Path) -> tuple[bytes, str]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return b"", "missing"
    return data, hashlib.sha256(data).hexdigest()


def get_lexicon_editor_snapshot() -> dict[str, str | None]:
    """Never offer a cached fallback as an editable version of a broken file."""
    try:
        data, revision = _read_file(_lexicon_path())
        text = "\n".join(parse_words(data.decode("utf-8")))
    except (OSError, ValueError, yaml.YAMLError):
        _LOGGER.warning("读取用户词库失败，已禁用词库编辑", exc_info=True)
        return {"lexicon_text": "", "lexicon_revision": None}
    return {"lexicon_text": text, "lexicon_revision": revision}


def update_lexicon_editor_text(
    text: str, *, expected_revision: str
) -> dict[str, object]:
    if not expected_revision:
        raise ValueError("未读取用户词库，请重新加载")
    words = [line.strip() for line in text.splitlines() if line.strip()]
    if len(words) > 5000:
        raise ValueError("user lexicon cannot contain more than 5000 entries")
    if any(len(word) > 500 for word in words):
        raise ValueError("a user lexicon entry cannot exceed 500 characters")

    path = _lexicon_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = yaml.safe_dump(
        {"words": words},
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=1000,
    ).encode("utf-8")
    revision = hashlib.sha256(serialized).hexdigest()
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as file:
            temporary = Path(file.name)
            file.write(serialized)
        with _write_lock:
            _, current = _read_file(path)
            if current != revision:
                if current != expected_revision:
                    raise ValueError("用户词库已在外部更改，本次未保存，请重新加载")
                temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {
        "entry_count": len(words),
        "lexicon_revision": revision,
        "apply_mode": "next_recording",
    }
