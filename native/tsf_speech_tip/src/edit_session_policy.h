#pragma once

#include <windows.h>
#include <atomic>
#include "protocol.h"

namespace caps_writer::tsf {

inline bool ReservesBegin(const FrameHeader& header) noexcept {
    return static_cast<Operation>(header.operation) == Operation::QueryContext &&
        header.status == 1;
}

inline bool BindsFocus(const FrameHeader& header) noexcept {
    return static_cast<Operation>(header.operation) == Operation::Begin || ReservesBegin(header);
}

// The pipe thread snapshots only a counter. HWND and COM identity alone
// cannot distinguish a continuous focus from a switch away and back.
class FocusGeneration {
public:
    void Changed() noexcept { ++value_; }
    std::uint64_t Current() const noexcept { return value_.load(); }
    bool Allows(const FrameHeader& header, std::uint64_t received) const noexcept {
        return !BindsFocus(header) || Current() == received;
    }
private:
    std::atomic<std::uint64_t> value_{0};
};

// A previously observed editor has changed, even if the foreground HWND
// remained identical. A reserved query must not authorize keyboard fallback.
inline Status LostEditTarget(const FrameHeader& header) noexcept {
    return ReservesBegin(header) ? Status::EditSessionFailed : Status::NoContext;
}

// Older v1 brokers never mark a query. Once negotiated, do not fall back to
// unbound BEGIN on a failed query, a late response, or a replay.
class BeginReservation {
public:
    void Start(const FrameHeader& query, std::uint64_t generation) noexcept {
        required_ = true;
        ready_ = false;
        session_ = query.session_id;
        generation_ = generation;
    }
    bool Finish(const FrameHeader& query, Status result) noexcept {
        if (!SameSession(query.session_id, session_)) return false;
        ready_ = result == Status::Applied;
        return true;
    }
    bool Required() const noexcept { return required_; }
    bool Consume(const FrameHeader& begin, std::uint64_t generation) noexcept {
        if (!required_) return true;
        if (!ready_ || !SameSession(begin.session_id, session_)) return false;
        ready_ = false;
        return generation == generation_;
    }
private:
    bool required_ = false;
    bool ready_ = false;
    std::uint64_t generation_ = 0;
    std::array<std::uint8_t, 16> session_{};
};

// Only a new composition follows focus. Existing revisions and rollback
// remain pinned to their original composition, even after a focus change.
inline bool CanBeginAtFocus(HWND received, HWND current, bool foreground,
                            bool same_context) noexcept {
    return foreground && same_context && received != nullptr && received == current;
}

// EndComposition is irreversible. A cancellation may cross that boundary only
// after both the replaced text and its original selection have been restored.
inline bool CanEndCancellation(
    HRESULT text_restore_result,
    HRESULT selection_restore_result) noexcept {
    return SUCCEEDED(text_restore_result) && SUCCEEDED(selection_restore_result);
}

}  // namespace caps_writer::tsf
