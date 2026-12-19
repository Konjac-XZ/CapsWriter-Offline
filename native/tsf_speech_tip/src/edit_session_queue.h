#pragma once

#include <deque>
#include <optional>
#include <utility>

#include "protocol.h"

namespace caps_writer::tsf {

// Externally serialized queue for received frames and TSF edit requests. Only a frame returned by
// StartNext() may own an outstanding ITfEditSession. Consecutive REVISE frames
// for the same session are snapshots, so only the newest pending snapshot must
// reach TSF. Control operations stay in the deque and therefore form ordering
// boundaries that revisions cannot cross.
template<class Item>
class PendingEdits {
public:
    // Both queues have independent budgets. Recovery can prepend one empty CANCEL.
    bool CanPush(const Item& item, std::size_t max_frames = 128,
                 std::size_t max_bytes = 2 * kMaxTextBytes) const noexcept {
        auto bytes = pending_bytes_;
        auto frames = pending_.size();
        if (ReplacesTail(item)) {
            const auto& tail = pending_.back();
            if (item.header.revision <= tail.header.revision) return true;
            bytes -= PayloadBytes(tail);
            --frames;
        }
        return frames < max_frames && bytes <= max_bytes &&
            PayloadBytes(item) <= max_bytes - bytes;
    }

    std::optional<Item> Push(Item frame) {
        if (ReplacesTail(frame)) {
            Item& tail = pending_.back();
            if (frame.header.revision <= tail.header.revision) return frame;
            pending_bytes_ -= PayloadBytes(tail);
            pending_bytes_ += PayloadBytes(frame);
            Item superseded = std::move(tail);
            tail = std::move(frame);
            return superseded;
        }
        pending_.push_back(std::move(frame));
        pending_bytes_ += PayloadBytes(pending_.back());
        return std::nullopt;
    }

    std::optional<Item> StartNext() {
        if (outstanding_ || pending_.empty()) {
            return std::nullopt;
        }
        outstanding_ = true;
        Item next = std::move(pending_.front());
        pending_bytes_ -= PayloadBytes(next);
        pending_.pop_front();
        return next;
    }

    // Recovery must precede frames received on a replacement pipe, while the
    // currently outstanding edit session retains its ownership until completion.
    void PushRecovery(Item frame) {
        pending_.push_front(std::move(frame));
        pending_bytes_ += PayloadBytes(pending_.front());
    }

    void DiscardPending() noexcept { pending_.clear(); pending_bytes_ = 0; }

    void Complete() noexcept { outstanding_ = false; }

    std::deque<Item> AbandonAndDrain() noexcept {
        outstanding_ = false;
        std::deque<Item> abandoned;
        pending_bytes_ = 0;
        abandoned.swap(pending_);
        return abandoned;
    }

    void Reset() noexcept {
        outstanding_ = false;
        DiscardPending();
    }

    [[nodiscard]] bool outstanding() const noexcept { return outstanding_; }
    [[nodiscard]] std::size_t pending_size() const noexcept { return pending_.size(); }

private:
    static std::size_t PayloadBytes(const Item& item) noexcept {
        return item.text.size() * sizeof(wchar_t);
    }
    bool ReplacesTail(const Item& item) const noexcept {
        return static_cast<Operation>(item.header.operation) == Operation::Revise &&
            !pending_.empty() && pending_.back().header.operation == item.header.operation &&
            SameSession(pending_.back().header.session_id, item.header.session_id);
    }
    std::size_t pending_bytes_ = 0;
    bool outstanding_ = false;
    std::deque<Item> pending_;
};

using EditSessionQueue = PendingEdits<Frame>;

}  // namespace caps_writer::tsf
