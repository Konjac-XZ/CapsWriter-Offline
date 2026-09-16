"""Summarize retained CapsWriter WARNING, ERROR, and CRITICAL log records."""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}[T ]\S+)\s+"
    r"(?P<level>WARNING|ERROR|CRITICAL)\s+(?P<body>.*)$"
)
FIELD_RE = re.compile(r"\bfields=(?P<fields>\{.*?\})(?:\s+exception=|$)")
VARIABLE_RE = re.compile(
    r"(?i)\b(?:event_id|failure_event_id|request_id|task_id|run|session|"
    r"active_session|generation_id|pid|tid|revision|seq)=[^\s,;)]+|"
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|"
    r"\b[0-9a-f]{32}\b|"
    r"\belapsed_ms=\d+(?:\.\d+)?|\bchars=\d+|\bclients=\d+"
)
DISCRIMINATORS = (
    "error_code",
    "reason",
    "result",
    "category",
    "code",
    "http_status",
    "rollback",
    "host",
)


@dataclass(frozen=True)
class Record:
    timestamp: datetime
    day: str
    level: str
    component: str
    pattern: str


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc)


def _component(path: Path, body: str) -> str:
    match = re.search(r"\bcomponent=(\w+)", body)
    if match:
        return match.group(1)
    if path.parent != path.parent.parent:
        prefix = path.parent.name.partition("_")[0]
        if prefix in {"core", "tip", "winui"}:
            return prefix
    return "legacy"


def _message(body: str) -> str:
    if " message=" in body:
        return body.split(" message=", 1)[1].split(" fields=", 1)[0]
    if ": " in body:
        return body.split(": ", 1)[1].split(" fields=", 1)[0]
    return body.split(" fields=", 1)[0]


def _pattern(body: str) -> str:
    event_match = re.search(r"\bevent=([^\s:]+)", body)
    event = event_match.group(1) if event_match else "legacy.message"
    message = " ".join(VARIABLE_RE.sub("<id>", _message(body)).split())
    fields_match = FIELD_RE.search(body)
    details: list[str] = []
    if fields_match:
        try:
            fields = json.loads(fields_match.group("fields"))
            details = [
                f"{key}={fields[key]}" for key in DISCRIMINATORS if key in fields
            ]
        except json.JSONDecodeError:
            pass
    if event != "log.message" and event != "legacy.message":
        message = event
    suffix = f" ({', '.join(details)})" if details else ""
    return f"{message}{suffix}"


def _records(log_root: Path) -> tuple[list[Record], int, int]:
    paths = sorted(log_root.glob("capswriter.log*"))
    paths.extend(sorted(log_root.glob("*/events.s*.log")))
    records: list[Record] = []
    malformed = 0
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not (match := LINE_RE.match(line.rstrip())):
                    continue
                try:
                    timestamp = _timestamp(match.group("timestamp"))
                except ValueError:
                    malformed += 1
                    continue
                body = match.group("body")
                records.append(
                    Record(
                        timestamp=timestamp,
                        day=timestamp.astimezone().date().isoformat(),
                        level=match.group("level"),
                        component=_component(path, body),
                        pattern=_pattern(body),
                    )
                )
    return records, len(paths), malformed


def _print_counter(title: str, counter: Counter[object]) -> None:
    print(f"\n{title}")
    for key, count in counter.most_common():
        print(f"{count:6}  {key}")


def summarize(log_root: Path, days: int, top: int) -> int:
    records, file_count, malformed = _records(log_root)
    if not file_count:
        print(f"No runtime logs found under {log_root}")
        return 1

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    recent = [record for record in records if record.timestamp >= cutoff]
    print(f"Log root: {log_root}")
    print(f"Files read: {file_count}; timestamp parse errors: {malformed}")
    print(f"All retained: {len(records)} severity records")
    print(
        f"Recent window: {cutoff.isoformat(timespec='seconds')} to {now.isoformat(timespec='seconds')}"
    )
    print(f"Recent records: {len(recent)}")

    _print_counter("All retained by level", Counter(record.level for record in records))
    _print_counter(
        "All retained by component and level",
        Counter((record.component, record.level) for record in records),
    )
    _print_counter(
        "Recent by day and level",
        Counter((record.day, record.level) for record in recent),
    )
    _print_counter(
        "Recent by component and level",
        Counter((record.component, record.level) for record in recent),
    )

    grouped: dict[tuple[str, str, str], list[datetime]] = defaultdict(list)
    for record in recent:
        grouped[(record.level, record.component, record.pattern)].append(
            record.timestamp
        )
    print(f"\nTop {top} recent patterns")
    ranked = sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0]))[:top]
    for (level, component, pattern), timestamps in ranked:
        first, last = min(timestamps), max(timestamps)
        print(
            f"{len(timestamps):6}  {level:<8} {component:<7} {pattern}\n"
            f"        first={first.isoformat(timespec='seconds')} last={last.isoformat(timespec='seconds')}"
        )
    return 0


def _self_test() -> None:
    line = (
        "2026-09-16T01:35:09.713Z ERROR event=delivery.final_failed: "
        'Final transcription could not be delivered safely fields={"reason":"unsafe"}'
    )
    match = LINE_RE.match(line)
    assert match and match.group("level") == "ERROR"
    assert _timestamp(match.group("timestamp")).tzinfo == timezone.utc
    assert _pattern(match.group("body")) == "delivery.final_failed (reason=unsafe)"
    print("self-test passed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        / "CapsWriter-Offline"
        / "Logs",
    )
    parser.add_argument(
        "--days", type=int, default=7, help="rolling recent window (default: 7)"
    )
    parser.add_argument(
        "--top", type=int, default=30, help="number of recent patterns (default: 30)"
    )
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        _self_test()
        return 0
    if args.days <= 0 or args.top <= 0:
        parser.error("--days and --top must be positive")
    return summarize(args.log_dir, args.days, args.top)


if __name__ == "__main__":
    raise SystemExit(main())
