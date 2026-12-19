#pragma once

#include <windows.h>
#include <mutex>
#include "edit_session_queue.h"

namespace caps_writer::tsf {

struct ReceivedFrame : Frame {
    HWND focus = nullptr;
    std::uint64_t focus_generation = 0;
};

// The window message carries only a wake-up. A disconnect invalidates all
// unread work and remains visible until consumed, even if posting fails.
class PipeInbox {
public:
    struct Delivery {
        std::uint64_t generation;
        bool disconnected;
        std::optional<ReceivedFrame> frame;
    };

    bool Push(ReceivedFrame frame, bool& wake, std::optional<ReceivedFrame>& stale) {
        std::scoped_lock lock(mutex_);
        if (!queue_.CanPush(frame)) return false;
        stale = queue_.Push(std::move(frame));
        wake = !std::exchange(wake_pending_, true);
        return true;
    }

    void Disconnect() {
        std::scoped_lock lock(mutex_);
        queue_.Reset();
        ++generation_;
        disconnected_ = true;
        wake_pending_ = true;
    }

    Delivery Take() {
        std::scoped_lock lock(mutex_);
        if (std::exchange(disconnected_, false)) return {generation_, true, {}};
        auto frame = queue_.StartNext();
        queue_.Complete();
        if (!frame) wake_pending_ = false;
        return {generation_, false, std::move(frame)};
    }

    bool IsCurrent(std::uint64_t generation) {
        std::scoped_lock lock(mutex_);
        return generation_ == generation;
    }

    void Reset() {
        std::scoped_lock lock(mutex_);
        queue_.Reset();
        disconnected_ = false;
        wake_pending_ = false;
        generation_ = 0;
    }

private:
    std::mutex mutex_;
    PendingEdits<ReceivedFrame> queue_;
    std::uint64_t generation_ = 0;
    bool disconnected_ = false;
    bool wake_pending_ = false;
};

}  // namespace caps_writer::tsf
