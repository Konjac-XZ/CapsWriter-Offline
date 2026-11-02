#pragma once

#include <cstdint>

namespace caps_writer::tsf {

enum class PipeRecoveryAction { Ready, Wait, Cancel };

// Activation-thread-only scheduling. Failed cancellation retains recovery
// responsibility; only disappearance of the composition completes recovery.
class PipeRecoveryState {
public:
    void Request() noexcept { pending_ = true; retry_after_ = 0; }
    void Reset() noexcept { pending_ = false; retry_after_ = 0; }
    [[nodiscard]] bool pending() const noexcept { return pending_; }

    PipeRecoveryAction Poll(
        std::uint64_t now, bool outstanding, bool composition_active,
        std::uint64_t retry_delay) noexcept {
        if (!pending_) {
            return PipeRecoveryAction::Ready;
        }
        if (outstanding) {
            return PipeRecoveryAction::Wait;
        }
        if (!composition_active) {
            Reset();
            return PipeRecoveryAction::Ready;
        }
        if (now < retry_after_) {
            return PipeRecoveryAction::Wait;
        }
        retry_after_ = now + retry_delay;
        return PipeRecoveryAction::Cancel;
    }

private:
    bool pending_ = false;
    std::uint64_t retry_after_ = 0;
};

}  // namespace caps_writer::tsf
