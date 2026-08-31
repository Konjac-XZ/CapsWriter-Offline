from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein

from .context_snapshot import TsfContextSnapshot


ANCHOR_SIZE = 96
MINIMUM_CONFIDENCE = 0.72
INCREMENTAL_MINIMUM_CONFIDENCE = 0.55
MINIMUM_TEXT_CONTINUITY = 0.5
MINIMUM_LENGTH_CONTINUITY = 0.4
MAXIMUM_NATIVE_RANGE_EXTENSION_UTF16_UNITS = 16


@dataclass(frozen=True, slots=True)
class ReconciledText:
    text: str
    alignment_score: float
    start: int
    end: int
    source: Literal["mapped", "native", "native_rebase"]
    left_anchor_score: float | None
    right_anchor_score: float | None
    text_score: float
    mapped_interval: tuple[int, int]
    native_interval: tuple[int, int]


@dataclass(frozen=True, slots=True)
class TrackingProposal:
    result: ReconciledText
    next_snapshot: TsfContextSnapshot


@dataclass(frozen=True, slots=True)
class _IntervalEvidence:
    confidence: float
    start: int
    end: int
    source: Literal["mapped", "native"]
    left_anchor_score: float | None
    right_anchor_score: float | None
    text_score: float


@dataclass(slots=True)
class IncrementalTextTracker:
    """Advance a tracked interval through consecutive stable snapshots."""

    snapshot: TsfContextSnapshot

    def propose(self, current: TsfContextSnapshot) -> TrackingProposal | None:
        native_extension = self._accept_bounded_native_range_extension(current)
        if native_extension is not None:
            return native_extension
        result = reconcile_tracked_text(
            self.snapshot,
            current,
            minimum_confidence=INCREMENTAL_MINIMUM_CONFIDENCE,
        )
        if result is None:
            return None
        return TrackingProposal(
            result=result,
            next_snapshot=TsfContextSnapshot(
                text=current.text,
                caret_offset=result.end,
                selection_start=result.start,
                selection_end=result.end,
                process_id=current.process_id,
                process_name=current.process_name,
            ),
        )

    def accept(self, proposal: TrackingProposal) -> None:
        """Advance only after the bridge validates a proposed association."""
        self.snapshot = proposal.next_snapshot

    def _accept_bounded_native_range_extension(
        self, current: TsfContextSnapshot
    ) -> TrackingProposal | None:
        """Propose a selection-only extension confirmed by the native tracker.

        TRACKING_REBASE changes the owned ITfRange without changing document
        text or its revision.  A normal document diff therefore maps the old
        end and can incorrectly discard the expanded native interval.  Accept
        only a strict, bounded, same-line extension with an unchanged start.
        """
        previous = self.snapshot
        if (
            current.text != previous.text
            or current.selection_start != previous.selection_start
            or current.selection_end <= previous.selection_end
            or current.selection_end > len(current.text)
        ):
            return None
        extension = current.text[previous.selection_end : current.selection_end]
        extension_units = len(extension.encode("utf-16-le")) // 2
        if (
            not 1 <= extension_units <= MAXIMUM_NATIVE_RANGE_EXTENSION_UTF16_UNITS
            or "\r" in extension
            or "\n" in extension
        ):
            return None
        result = ReconciledText(
            text=current.text[current.selection_start : current.selection_end],
            alignment_score=1.0,
            start=current.selection_start,
            end=current.selection_end,
            source="native_rebase",
            left_anchor_score=1.0,
            right_anchor_score=1.0,
            text_score=1.0,
            mapped_interval=(previous.selection_start, previous.selection_end),
            native_interval=(current.selection_start, current.selection_end),
        )
        return TrackingProposal(result=result, next_snapshot=current)

    def recover(self, proposal: TrackingProposal) -> None:
        """Restart the incremental chain after validated baseline recovery."""
        self.accept(proposal)


def reconcile_tracked_text(
    baseline: TsfContextSnapshot,
    current: TsfContextSnapshot,
    *,
    minimum_confidence: float = MINIMUM_CONFIDENCE,
) -> ReconciledText | None:
    """Map the baseline selection through a whole-window text alignment."""
    if baseline.selection_end < baseline.selection_start:
        return None
    opcodes = Levenshtein.opcodes(baseline.text, current.text)
    start = _map_boundary(opcodes, baseline.selection_start, include_insert=False)
    end = _map_boundary(opcodes, baseline.selection_end, include_insert=True)
    if start is None or end is None or not 0 <= start <= end <= len(current.text):
        return None

    mapped_interval = (start, end)
    candidates = [mapped_interval]
    native_interval = (current.selection_start, current.selection_end)
    if native_interval != candidates[0] and 0 <= native_interval[0] <= native_interval[
        1
    ] <= len(current.text):
        candidates.append(native_interval)

    left = baseline.text[
        max(0, baseline.selection_start - ANCHOR_SIZE) : baseline.selection_start
    ]
    right = baseline.text[baseline.selection_end : baseline.selection_end + ANCHOR_SIZE]
    original = baseline.text[baseline.selection_start : baseline.selection_end]
    scored: list[_IntervalEvidence] = []
    for item_start, item_end in candidates:
        evidence = _interval_evidence(
            original,
            left,
            right,
            current.text,
            item_start,
            item_end,
            source=(
                "mapped" if (item_start, item_end) == mapped_interval else "native"
            ),
        )
        if evidence is not None:
            scored.append(evidence)
    if not scored:
        return None
    chosen = _choose_interval(
        scored,
        mapped_interval=mapped_interval,
        native_interval=native_interval,
        current_text=current.text,
        minimum_confidence=minimum_confidence,
    )
    accepted_confidence = (
        min(minimum_confidence, 0.4)
        if (chosen.start, chosen.end) == native_interval
        else minimum_confidence
    )
    if chosen.confidence < accepted_confidence:
        return None
    candidate = current.text[chosen.start : chosen.end]
    return ReconciledText(
        text=candidate,
        alignment_score=chosen.confidence,
        start=chosen.start,
        end=chosen.end,
        source=chosen.source,
        left_anchor_score=chosen.left_anchor_score,
        right_anchor_score=chosen.right_anchor_score,
        text_score=chosen.text_score,
        mapped_interval=mapped_interval,
        native_interval=native_interval,
    )


def has_meaningful_tracking_anchor(snapshot: TsfContextSnapshot) -> bool:
    """Return whether the tracked span has non-whitespace surrounding text."""
    left = snapshot.text[: snapshot.selection_start]
    right = snapshot.text[snapshot.selection_end :]
    return bool(left.strip() or right.strip())


def is_plausible_tracking_edit(previous: str, candidate: str) -> bool:
    """Reject whole-control replacement while retaining ordinary local edits."""
    before = previous.strip()
    after = candidate.strip()
    if not before or not after:
        return False
    if before == after:
        return True
    longest = max(len(before), len(after))
    shortest = min(len(before), len(after))
    if shortest / longest < MINIMUM_LENGTH_CONTINUITY:
        return False
    return fuzz.ratio(before, after) / 100.0 >= MINIMUM_TEXT_CONTINUITY


def _choose_interval(
    scored: list[_IntervalEvidence],
    *,
    mapped_interval: tuple[int, int],
    native_interval: tuple[int, int],
    current_text: str,
    minimum_confidence: float,
) -> _IntervalEvidence:
    by_interval = {(item.start, item.end): item for item in scored}
    native_score = by_interval.get(native_interval)
    mapped_score = by_interval.get(mapped_interval)
    # The live TSF range is strong positional evidence even when the user has
    # rewritten both the target and one adjacent anchor in a single edit.
    native_minimum = min(minimum_confidence, 0.4)
    if native_score is None or native_score.confidence < native_minimum:
        return max(scored, key=lambda item: item.confidence)
    if mapped_score is None:
        return native_score

    mapped_text = current_text[slice(*mapped_interval)]
    native_text = current_text[slice(*native_interval)]
    # A live range that crosses a line boundary while the document-aligned
    # interval remains on one line has almost certainly slid sideways.  This
    # was observed repeatedly in Obsidian: the native interval started with
    # the last character of the previous list item and ended just before the
    # last character of the edited item.  The native score can still be high
    # because most of the target is intact, so prefer the mapped interval when
    # it has enough independent support.
    native_crosses_adjacent_line = (
        native_interval != (0, len(current_text))
        and ("\n" in native_text or "\r" in native_text)
        and "\n" not in mapped_text
        and "\r" not in mapped_text
    )
    if native_crosses_adjacent_line and mapped_score.confidence >= native_minimum:
        return mapped_score
    boundary_repair = abs(len(mapped_text) - len(native_text)) <= 2 and (
        mapped_text.endswith(native_text) or mapped_text.startswith(native_text)
    )
    if boundary_repair and mapped_score.confidence > native_score.confidence:
        return mapped_score
    return native_score


def _interval_evidence(
    original: str,
    left: str,
    right: str,
    current_text: str,
    start: int,
    end: int,
    *,
    source: Literal["mapped", "native"],
) -> _IntervalEvidence | None:
    candidate = current_text[start:end]
    current_left = current_text[max(0, start - len(left)) : start]
    current_right = current_text[end : end + len(right)]
    weighted_scores: list[tuple[float, float]] = []
    left_score = fuzz.ratio(left, current_left) / 100.0 if left.strip() else None
    right_score = fuzz.ratio(right, current_right) / 100.0 if right.strip() else None
    text_score = (
        fuzz.ratio(original, candidate) / 100.0 if original or candidate else 1.0
    )
    if left.strip():
        assert left_score is not None
        weighted_scores.append((left_score, 0.4))
    if right.strip():
        assert right_score is not None
        weighted_scores.append((right_score, 0.4))
    if original or candidate:
        weighted_scores.append((text_score, 0.2))
    if not weighted_scores:
        return None
    confidence = sum(score * weight for score, weight in weighted_scores) / sum(
        weight for _, weight in weighted_scores
    )
    return _IntervalEvidence(
        confidence=confidence,
        start=start,
        end=end,
        source=source,
        left_anchor_score=left_score,
        right_anchor_score=right_score,
        text_score=text_score,
    )


def _map_boundary(opcodes, position: int, *, include_insert: bool) -> int | None:
    insertion_at_boundary: tuple[int, int] | None = None
    for opcode in opcodes:
        tag, source_start, source_end, dest_start, dest_end = opcode
        if tag == "insert" and source_start == position:
            insertion_at_boundary = (dest_start, dest_end)
            continue
        if source_start <= position <= source_end:
            if tag == "equal":
                mapped = dest_start + min(
                    position - source_start, dest_end - dest_start
                )
            elif position >= source_end:
                mapped = dest_end
            else:
                mapped = dest_start
            if insertion_at_boundary is not None:
                return (
                    insertion_at_boundary[1]
                    if include_insert
                    else insertion_at_boundary[0]
                )
            return mapped
    if insertion_at_boundary is not None:
        return insertion_at_boundary[1] if include_insert else insertion_at_boundary[0]
    return None
