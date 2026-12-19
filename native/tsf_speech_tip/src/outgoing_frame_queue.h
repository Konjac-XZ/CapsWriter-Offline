#pragma once

#include <algorithm>
#include <cstddef>
#include <deque>
#include <utility>

#include "protocol.h"

namespace caps_writer::tsf {

inline constexpr std::uint32_t kCurrentTrackingSnapshotStatus = 1;
inline constexpr std::size_t kOutgoingBytes = 8 * 1024 * 1024;
inline constexpr std::size_t kTrackingCharacters = 256 * 1024;

inline bool FitsWire(const Frame& frame) noexcept {
    return frame.text.size() <= kMaxTextBytes / sizeof(wchar_t) &&
        frame.header.text_bytes == frame.text.size() * sizeof(wchar_t);
}

enum class EnqueueResult { Added, Replaced, Dropped, Restart };

inline int DeliveryPriority(const Frame& frame) noexcept {
    const auto operation = static_cast<Operation>(frame.header.operation);
    if (operation == Operation::TrackingDiagnostic || operation == Operation::NativeDiagnostic) {
        return 0;
    }
    if (operation == Operation::TrackingSnapshot &&
        frame.header.status == kCurrentTrackingSnapshotStatus) {
        return 1;
    }
    return 2;
}

inline EnqueueResult EnqueueOutgoing(
    std::deque<Frame>& outgoing,
    Frame frame,
    std::size_t maximum_frames) {
    if (!FitsWire(frame)) {
        return DeliveryPriority(frame) == 2 ? EnqueueResult::Restart : EnqueueResult::Dropped;
    }
    const bool is_current =
        frame.header.operation ==
            static_cast<std::uint16_t>(Operation::TrackingSnapshot) &&
        frame.header.status == kCurrentTrackingSnapshotStatus;
    bool replaced = false;
    if (is_current) {
        const auto existing = std::find_if(
            outgoing.begin(),
            outgoing.end(),
            [&frame](const Frame& queued) {
                return queued.header.operation == frame.header.operation &&
                    queued.header.status == kCurrentTrackingSnapshotStatus &&
                    SameSession(
                        queued.header.session_id, frame.header.session_id);
            });
        if (existing != outgoing.end()) {
            outgoing.erase(existing);
            replaced = true;
        }
    }

    std::size_t bytes = frame.header.text_bytes;
    if (bytes) {
        for (const auto& item : outgoing) bytes += item.header.text_bytes;
    }
    while (outgoing.size() >= maximum_frames || bytes > kOutgoingBytes) {
        const auto candidate = std::min_element(
            outgoing.begin(), outgoing.end(), [](const Frame& left, const Frame& right) {
                return DeliveryPriority(left) < DeliveryPriority(right);
            });
        const int priority = DeliveryPriority(frame);
        if (candidate == outgoing.end() || DeliveryPriority(*candidate) == 2 ||
            DeliveryPriority(*candidate) > priority) {
            return priority == 2 ? EnqueueResult::Restart : EnqueueResult::Dropped;
        }
        if (bytes) bytes -= candidate->header.text_bytes;
        outgoing.erase(candidate);
    }
    outgoing.push_back(std::move(frame));
    return replaced ? EnqueueResult::Replaced : EnqueueResult::Added;
}

}  // namespace caps_writer::tsf
