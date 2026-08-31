#pragma once

#include <algorithm>
#include <cstddef>
#include <limits>
#include <optional>
#include <string_view>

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
    tracked.start = std::min(tracked.start, current_size);
    tracked.end = std::min(std::max(tracked.start, tracked.end), current_size);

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
        return tracked;
    }
    if (change.old_end <= tracked.start) {
        tracked.start = shifted(tracked.start);
        tracked.end = shifted(tracked.end);
        return tracked;
    }
    if (change.old_start >= tracked.end) {
        return tracked;
    }

    const std::size_t rebased_start = change.old_start <= tracked.start
        ? change.old_start
        : tracked.start;
    const std::size_t rebased_end = change.old_end >= tracked.end
        ? change.new_end
        : shifted(tracked.end);
    return {
        std::min(rebased_start, current_size),
        std::min(std::max(rebased_start, rebased_end), current_size),
    };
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
