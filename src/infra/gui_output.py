"""Strict CW_GUI protocol v2 writer.

The frame discriminator is ``type``. Diagnostic machine identity remains
``event``; this avoids the duplicate-JSON-key ambiguity in protocol v1.
"""

from __future__ import annotations

import json
import sys
from typing import Any

MARKER = "CW_GUI:"
PROTOCOL_VERSION = 2


def _emit_payload(payload: dict[str, Any]) -> None:
    if getattr(sys.stdout, "isatty", lambda: False)():
        return
    frame = {"protocol_version": PROTOCOL_VERSION, **payload}
    line = MARKER + json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
    encoded = (line + "\n").encode("utf-8")
    # The protocol is a UTF-8 byte protocol. Bypass a redirected TextIOWrapper
    # that may still have inherited GBK from a non-UTF-8 Windows locale.
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(encoded)
        buffer.flush()
    else:
        # StringIO and similar test/detached streams have no byte buffer.
        sys.stdout.write(encoded.decode("utf-8"))
        sys.stdout.flush()


def gui_event(frame_type: str, **payload: Any) -> None:
    """Emit one explicit v2 frame; empty user-visible log entries are rejected."""
    try:
        normalized_type = str(frame_type).strip()
        if not normalized_type:
            raise ValueError("GUI frame type cannot be empty")
        if (
            normalized_type == "log_event"
            and not str(payload.get("message", "")).strip()
        ):
            return
        _emit_payload({"type": normalized_type, **payload})
    except Exception as exc:
        try:
            stderr = sys.__stderr__
            if stderr is None:
                return
            stderr.write(
                f"CW_GUI fallback type={type(exc).__name__} message="
                f"{str(exc).strip() or '<no message>'}\n"
            )
        except Exception:
            pass


def gui_log_event(
    level: str,
    event: str,
    message: str,
    event_id: str,
    **fields: Any,
) -> None:
    gui_event(
        "log_event",
        level=str(level).upper(),
        event=str(event),
        message=str(message),
        event_id=str(event_id),
        fields=fields,
    )
