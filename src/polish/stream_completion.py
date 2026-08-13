from __future__ import annotations

import asyncio
import inspect
import time
import unicodedata
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from rapidfuzz.distance import LCSseq


HIGH_CONFIDENCE_IDLE_SECONDS = 0.5

_MIN_RELAXED_SOURCE_CHARS = 8
_MIN_OUTPUT_LENGTH_RATIO = 0.85
_MAX_OUTPUT_LENGTH_RATIO = 1.25
_MIN_SOURCE_COVERAGE = 0.92
_MIN_OUTPUT_COVERAGE = 0.82
_MIN_EDGE_COVERAGE = 0.85
_EDGE_WINDOW_CHARS = 12

_TERMINAL_CHARS = frozenset("。！？!?….;；")
_OPEN_TO_CLOSE = {
    "(": ")",
    "[": "]",
    "{": "}",
    "（": "）",
    "［": "］",
    "【": "】",
    "《": "》",
    "〈": "〉",
    "「": "」",
    "『": "』",
    "“": "”",
    "‘": "’",
}
_CLOSING_CHARS = frozenset(_OPEN_TO_CLOSE.values())
_SAFE_CLOSING_CHARS = _CLOSING_CHARS | frozenset({'"', "'", "`"})


@dataclass(frozen=True, slots=True)
class CompletionConfidence:
    eligible: bool
    source_chars: int
    output_chars: int
    source_coverage: float = 0.0
    output_coverage: float = 0.0
    head_coverage: float = 0.0
    tail_coverage: float = 0.0


def _semantic_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        char for char in normalized if unicodedata.category(char).startswith(("L", "N"))
    )


def _is_escaped(text: str, index: int) -> bool:
    backslashes = 0
    index -= 1
    while index >= 0 and text[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _has_balanced_structures(text: str) -> bool:
    stack: list[str] = []
    straight_quote: str | None = None
    inline_backtick_open = False
    index = 0

    while index < len(text):
        if text.startswith("```", index) and not _is_escaped(text, index):
            if stack and stack[-1] == "```":
                stack.pop()
            else:
                stack.append("```")
            index += 3
            continue

        if stack and stack[-1] == "```":
            index += 1
            continue

        char = text[index]
        if char == "`" and not _is_escaped(text, index):
            inline_backtick_open = not inline_backtick_open
            index += 1
            continue

        if char in {'"', "'"} and not _is_escaped(text, index):
            is_apostrophe = (
                char == "'"
                and index > 0
                and index + 1 < len(text)
                and text[index - 1].isalnum()
                and text[index + 1].isalnum()
            )
            if not is_apostrophe:
                if straight_quote == char:
                    straight_quote = None
                elif straight_quote is None:
                    straight_quote = char
                else:
                    return False
            index += 1
            continue

        if straight_quote is None and not inline_backtick_open:
            if char in _OPEN_TO_CLOSE:
                stack.append(_OPEN_TO_CLOSE[char])
            elif char in _CLOSING_CHARS:
                if not stack or stack[-1] != char:
                    return False
                stack.pop()
        index += 1

    return not stack and straight_quote is None and not inline_backtick_open


def _has_safe_ending(text: str) -> bool:
    stripped = text.rstrip()
    if not stripped or not _has_balanced_structures(stripped):
        return False
    if stripped.endswith("```"):
        return True
    return stripped[-1] in _TERMINAL_CHARS or stripped[-1] in _SAFE_CLOSING_CHARS


def evaluate_completion_confidence(
    source_text: str | None,
    output_text: str,
) -> CompletionConfidence:
    source = _semantic_text(source_text or "")
    output = _semantic_text(output_text)
    source_chars = len(source)
    output_chars = len(output)
    rejected = CompletionConfidence(False, source_chars, output_chars)

    if not source or not output or not _has_safe_ending(output_text):
        return rejected

    if source_chars < _MIN_RELAXED_SOURCE_CHARS:
        if source != output:
            return rejected
        return CompletionConfidence(
            True,
            source_chars,
            output_chars,
            source_coverage=1.0,
            output_coverage=1.0,
            head_coverage=1.0,
            tail_coverage=1.0,
        )

    length_ratio = output_chars / source_chars
    if not _MIN_OUTPUT_LENGTH_RATIO <= length_ratio <= _MAX_OUTPUT_LENGTH_RATIO:
        return rejected

    matched = int(LCSseq.similarity(source, output))
    source_coverage = matched / source_chars
    output_coverage = matched / output_chars

    edge_chars = min(_EDGE_WINDOW_CHARS, source_chars)
    output_edge_chars = min(output_chars, edge_chars * 2)
    head_matched = int(
        LCSseq.similarity(source[:edge_chars], output[:output_edge_chars])
    )
    tail_matched = int(
        LCSseq.similarity(source[-edge_chars:], output[-output_edge_chars:])
    )
    head_coverage = head_matched / edge_chars
    tail_coverage = tail_matched / edge_chars
    eligible = (
        source_coverage >= _MIN_SOURCE_COVERAGE
        and output_coverage >= _MIN_OUTPUT_COVERAGE
        and head_coverage >= _MIN_EDGE_COVERAGE
        and tail_coverage >= _MIN_EDGE_COVERAGE
    )
    return CompletionConfidence(
        eligible,
        source_chars,
        output_chars,
        source_coverage,
        output_coverage,
        head_coverage,
        tail_coverage,
    )


T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class StreamRead(Generic[T]):
    item: T | None = None
    high_confidence_idle: bool = False


class HighConfidenceStreamGuard:
    def __init__(
        self,
        source_text: str | None,
        *,
        idle_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source_text = source_text
        self._idle_seconds = (
            HIGH_CONFIDENCE_IDLE_SECONDS if idle_seconds is None else idle_seconds
        )
        self._clock = clock
        self._last_text: str | None = None
        self._eligible_since: float | None = None
        self._confidence = CompletionConfidence(False, 0, 0)

    @property
    def confidence(self) -> CompletionConfidence:
        return self._confidence

    @property
    def idle_seconds(self) -> float:
        return self._idle_seconds

    def observe_text(self, text: str) -> CompletionConfidence:
        if text == self._last_text:
            return self._confidence

        self._last_text = text
        self._confidence = evaluate_completion_confidence(self._source_text, text)
        self._eligible_since = self._clock() if self._confidence.eligible else None
        return self._confidence

    def remaining_idle_seconds(self) -> float | None:
        if self._eligible_since is None:
            return None
        elapsed = self._clock() - self._eligible_since
        return max(0.0, self._idle_seconds - elapsed)

    async def read_next(self, iterator: AsyncIterator[T]) -> StreamRead[T]:
        remaining = self.remaining_idle_seconds()
        if remaining is None:
            return StreamRead(item=await anext(iterator))
        try:
            async with asyncio.timeout(remaining):
                return StreamRead(item=await anext(iterator))
        except TimeoutError:
            return StreamRead(high_confidence_idle=True)


async def close_async_stream(stream: Any) -> bool:
    close = getattr(stream, "close", None)
    if not callable(close):
        close = getattr(stream, "aclose", None)
    if not callable(close):
        return False
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


__all__ = [
    "CompletionConfidence",
    "HIGH_CONFIDENCE_IDLE_SECONDS",
    "HighConfidenceStreamGuard",
    "StreamRead",
    "close_async_stream",
    "evaluate_completion_confidence",
]
