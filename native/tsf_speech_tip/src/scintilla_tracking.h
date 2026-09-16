#pragma once

#include <algorithm>
#include <cstddef>
#include <limits>
#include <optional>
#include <string>
#include <string_view>

#include "tracking_tail_policy.h"

namespace caps_writer::tsf {

struct ScintillaByteRange {
    std::size_t start = 0;
    std::size_t end = 0;
};

struct ScintillaDocumentChange {
    std::size_t old_start = 0;
    std::size_t old_end = 0;
    std::size_t new_end = 0;
};

enum class ScintillaTextEditKind {
    Insert,
    Delete,
};

struct ScintillaTextEdit {
    ScintillaTextEditKind kind = ScintillaTextEditKind::Insert;
    std::size_t position = 0;
    std::size_t length = 0;
};

enum class ScintillaTailRecoveryKind {
    None,
    Punctuation,
    Substantive,
};

constexpr std::size_t kMaximumScintillaTailRecoveryUnits = 16;

struct ScintillaTailRecoveryState {
    ScintillaTailRecoveryKind kind = ScintillaTailRecoveryKind::None;
    std::size_t captured_units = 0;
    bool terminal_seen = false;

    constexpr bool active() const noexcept {
        return kind != ScintillaTailRecoveryKind::None;
    }

    constexpr void Reset() noexcept {
        kind = ScintillaTailRecoveryKind::None;
        captured_units = 0;
        terminal_seen = false;
    }
};

struct ScintillaTailRecoverySelection {
    std::size_t accepted_units = 0;
    bool close = false;
    bool reject = false;
    bool terminal_seen = false;
};

inline ScintillaTailRecoveryKind ClassifyScintillaTailDeletion(
    std::wstring_view deleted) noexcept {
    if (deleted.empty()) {
        return ScintillaTailRecoveryKind::None;
    }
    return std::all_of(
               deleted.begin(), deleted.end(), IsTrackingTailPunctuation)
        ? ScintillaTailRecoveryKind::Punctuation
        : ScintillaTailRecoveryKind::Substantive;
}

constexpr bool IsScintillaTailRecoveryCaretAtEnd(
    std::size_t current,
    std::size_t anchor,
    std::size_t tracked_end) noexcept {
    return current == anchor && current == tracked_end;
}

// Select the prefix of a boundary insertion that still belongs to a tracked
// sentence-tail replacement. wchar_t is UTF-16 on Windows, so the returned
// unit count can be used both for the safety limit and for slicing the input.
inline ScintillaTailRecoverySelection SelectScintillaTailRecoveryInsertion(
    const ScintillaTailRecoveryState& state,
    std::wstring_view inserted) noexcept {
    ScintillaTailRecoverySelection selection{};
    selection.terminal_seen = state.terminal_seen;
    if (!state.active() || inserted.empty()) {
        selection.close = inserted.empty();
        return selection;
    }

    std::size_t accepted = 0;
    for (; accepted < inserted.size(); ++accepted) {
        const wchar_t value = inserted[accepted];
        if (value == L'\r' || value == L'\n') {
            selection.close = true;
            break;
        }
        if (selection.terminal_seen) {
            if (!IsTrackingClosingPunctuation(value)) {
                selection.close = true;
                break;
            }
            continue;
        }
        if (state.kind == ScintillaTailRecoveryKind::Punctuation &&
            !IsTrackingSentencePunctuation(value)) {
            selection.close = true;
            break;
        }
        if (IsTrackingSentencePunctuation(value)) {
            selection.terminal_seen = true;
        }
    }

    if (state.captured_units + accepted >
        kMaximumScintillaTailRecoveryUnits) {
        selection.reject = true;
        selection.close = true;
        selection.accepted_units = 0;
        return selection;
    }
    selection.accepted_units = accepted;
    return selection;
}

inline std::optional<ScintillaDocumentChange> FindScintillaDocumentChange(
    std::string_view previous,
    std::string_view current,
    bool align_utf8_boundaries = false) noexcept {
    if (previous == current) {
        return std::nullopt;
    }

    std::size_t prefix = 0;
    const std::size_t shared = std::min(previous.size(), current.size());
    while (prefix < shared && previous[prefix] == current[prefix]) {
        ++prefix;
    }

    std::size_t suffix = 0;
    while (suffix < previous.size() - prefix &&
           suffix < current.size() - prefix &&
           previous[previous.size() - suffix - 1] ==
               current[current.size() - suffix - 1]) {
        ++suffix;
    }

    std::size_t old_end = previous.size() - suffix;
    std::size_t new_end = current.size() - suffix;
    if (align_utf8_boundaries) {
        const auto is_continuation = [](char value) noexcept {
            return (static_cast<unsigned char>(value) & 0xC0U) == 0x80U;
        };
        while (prefix > 0 && prefix < previous.size() &&
               is_continuation(previous[prefix])) {
            --prefix;
        }
        while (old_end < previous.size() &&
               is_continuation(previous[old_end])) {
            ++old_end;
        }
        while (new_end < current.size() &&
               is_continuation(current[new_end])) {
            ++new_end;
        }
    }
    return ScintillaDocumentChange{
        prefix,
        old_end,
        new_end,
    };
}

// Rebase a committed byte range across the single combined replacement found
// between two polling snapshots. The start has forward affinity and the end
// has backward affinity, matching the generic TSF tracker's inward gravity.
inline ScintillaByteRange RebaseScintillaTrackedRange(
    ScintillaByteRange tracked,
    const ScintillaDocumentChange& change,
    std::size_t current_size) noexcept {
    // The tracked anchors and change.old_* are both expressed in coordinates
    // from the previous snapshot. Do not clamp the old anchors to the new
    // document size before applying delta: a deletion would otherwise shorten
    // an EOF-bound range once here and a second time in shifted().
    tracked.end = std::max(tracked.start, tracked.end);
    const auto clamp = [current_size](ScintillaByteRange range) noexcept {
        range.start = std::min(range.start, current_size);
        range.end = std::min(
            std::max(range.start, range.end), current_size);
        return range;
    };

    const std::ptrdiff_t delta =
        static_cast<std::ptrdiff_t>(change.new_end - change.old_start) -
        static_cast<std::ptrdiff_t>(change.old_end - change.old_start);
    const auto shifted = [current_size, delta](std::size_t position) noexcept {
        const std::ptrdiff_t value = static_cast<std::ptrdiff_t>(position) + delta;
        if (value <= 0) {
            return std::size_t{0};
        }
        return std::min(static_cast<std::size_t>(value), current_size);
    };

    if (change.old_start == change.old_end) {
        if (change.old_start <= tracked.start) {
            tracked.start = shifted(tracked.start);
            tracked.end = shifted(tracked.end);
        } else if (change.old_start < tracked.end) {
            tracked.end = shifted(tracked.end);
        }
        return clamp(tracked);
    }
    if (change.old_end <= tracked.start) {
        tracked.start = shifted(tracked.start);
        tracked.end = shifted(tracked.end);
        return clamp(tracked);
    }
    if (change.old_start >= tracked.end) {
        return clamp(tracked);
    }

    const std::size_t rebased_start = change.old_start <= tracked.start
        ? change.old_start
        : tracked.start;
    const std::size_t rebased_end = change.old_end >= tracked.end
        ? change.new_end
        : shifted(tracked.end);
    return clamp({
        std::min(rebased_start, current_size),
        std::min(std::max(rebased_start, rebased_end), current_size),
    });
}

inline bool ApplyScintillaTextEdit(
    ScintillaByteRange* tracked,
    std::size_t* document_size,
    const ScintillaTextEdit& edit) noexcept {
    if (tracked == nullptr || document_size == nullptr || edit.length == 0 ||
        tracked->start > tracked->end || tracked->end > *document_size ||
        edit.position > *document_size) {
        return false;
    }
    ScintillaDocumentChange change{};
    std::size_t current_size = *document_size;
    if (edit.kind == ScintillaTextEditKind::Insert) {
        if (edit.length > std::numeric_limits<std::size_t>::max() - current_size) {
            return false;
        }
        change = {edit.position, edit.position, edit.position + edit.length};
        current_size += edit.length;
    } else {
        if (edit.length > current_size - edit.position) {
            return false;
        }
        change = {
            edit.position, edit.position + edit.length, edit.position};
        current_size -= edit.length;
    }
    *tracked = RebaseScintillaTrackedRange(*tracked, change, current_size);
    *document_size = current_size;
    return true;
}

// The post-commit caret is the primary positional evidence. Searching only a
// bounded neighbourhood resolves repeated text by choosing the occurrence
// whose end is closest to that caret rather than the first textual match.
inline std::optional<ScintillaByteRange> LocateScintillaCommittedText(
    std::string_view document,
    std::string_view committed,
    std::size_t caret,
    std::size_t search_radius) noexcept {
    if (committed.empty()) {
        return std::nullopt;
    }
    caret = std::min(caret, document.size());
    if (caret >= committed.size()) {
        const std::size_t direct_start = caret - committed.size();
        if (document.substr(direct_start, committed.size()) == committed) {
            return ScintillaByteRange{direct_start, caret};
        }
    }

    const std::size_t lower = caret > search_radius ? caret - search_radius : 0;
    const std::size_t upper = std::min(
        document.size(),
        caret > std::numeric_limits<std::size_t>::max() - search_radius
            ? document.size()
            : caret + search_radius);
    std::optional<ScintillaByteRange> best;
    std::size_t best_distance = std::numeric_limits<std::size_t>::max();
    std::size_t position = document.find(committed, lower);
    while (position != std::string_view::npos && position <= upper &&
           committed.size() <= document.size() - position) {
        const std::size_t end = position + committed.size();
        if (end > upper) {
            break;
        }
        const std::size_t distance = end > caret ? end - caret : caret - end;
        if (!best.has_value() || distance < best_distance ||
            (distance == best_distance && position > best->start)) {
            best = ScintillaByteRange{position, end};
            best_distance = distance;
        }
        position = document.find(committed, position + 1);
    }
    return best;
}

}  // namespace caps_writer::tsf
